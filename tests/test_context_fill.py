"""AO-76: a ticket run reports how full its context is, by the model's real context window, so a long stage session
starts fresh (AO-35); and every compaction is counted on the run."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock

from mimions.app import Office
from mimions.config import Settings
from mimions.domain.run import TurnResult, TurnStatus
from mimions.runtimes import claude_sdk
from mimions.runtimes.base import GateDecision, GateResult, TurnSpec
from mimions.runtimes.claude_sdk import ClaudeSdkRuntime

from .fakes import FakeRuntime, TurnCtx
from .seed import seed_db

OPUS = "claude-opus-5-5"


# ---- AC-1, AC-3, AC-4: what the Claude runtime reports for a ticket run ---------------------------------------------


class Gate:
    async def before_tool(self, tool: str, args: dict[str, Any], tool_use_id: str | None) -> GateResult:
        return GateResult(GateDecision.ALLOW)

    async def after_tool(self, tool: str, args: dict[str, Any], result: Any) -> None:
        return None


class ScriptedClient:
    """Stands in for ClaudeSDKClient: answers the query with the messages of `ScriptedClient.messages`."""

    messages: list[Any] = []

    def __init__(self, options: Any) -> None:
        self.options = options

    async def __aenter__(self) -> ScriptedClient:
        return self

    async def __aexit__(self, *exc: Any) -> None:
        return None

    async def query(self, prompt: str) -> None:
        return None

    async def receive_response(self) -> AsyncIterator[Any]:
        for message in ScriptedClient.messages:
            yield message


@pytest.fixture
def scripted(monkeypatch: pytest.MonkeyPatch) -> type[ScriptedClient]:
    ScriptedClient.messages = []
    monkeypatch.setattr(claude_sdk, "ClaudeSDKClient", ScriptedClient)
    return ScriptedClient


def answer(usage: dict[str, int] | None, *, subagent: str | None = None) -> AssistantMessage:
    return AssistantMessage([TextBlock("Đã sửa hàm total")], model=OPUS, parent_tool_use_id=subagent, usage=usage, message_id=f"m-{id(usage)}")


def result(model_usage: dict[str, Any] | None = None) -> ResultMessage:
    return ResultMessage("success", 1, 1, False, 1, "sess-1", usage={"input_tokens": 3, "output_tokens": 2}, model_usage=model_usage)


async def ticket_turn() -> TurnResult:
    spec = TurnSpec(run_id="run-1", prompt="Làm tiếp build", cwd=Path.cwd(), system_prompt="sys", model=OPUS, tools=["Read"])

    async def sink(_kind: str, _payload: dict[str, Any]) -> None:
        return None

    return await ClaudeSdkRuntime().run_turn(spec, Gate(), sink)


async def test_ac1_ticket_run_reports_the_context_of_its_last_answer(scripted: type[ScriptedClient]) -> None:
    scripted.messages = [
        answer({"input_tokens": 5, "cache_read_input_tokens": 20_000, "cache_creation_input_tokens": 1000}),
        answer({"input_tokens": 3, "cache_read_input_tokens": 90_000, "cache_creation_input_tokens": 7000, "output_tokens": 400}),
        result(),
    ]

    turn = await ticket_turn()

    assert turn.context_tokens == 97_003


async def test_ac1_subagent_answer_after_the_last_main_answer_is_left_out(scripted: type[ScriptedClient]) -> None:
    scripted.messages = [
        answer({"input_tokens": 3, "cache_read_input_tokens": 90_000, "cache_creation_input_tokens": 7000}),
        answer({"input_tokens": 500_000}, subagent="toolu_1"),
        result(),
    ]

    turn = await ticket_turn()

    assert turn.context_tokens == 97_003


async def test_ac1_ticket_run_without_usage_reports_no_context(scripted: type[ScriptedClient]) -> None:
    scripted.messages = [answer(None), result()]

    turn = await ticket_turn()

    assert turn.context_tokens == 0


async def test_ac3_ticket_run_reports_the_context_window_the_cli_gives(scripted: type[ScriptedClient]) -> None:
    scripted.messages = [answer({"input_tokens": 3}), result({OPUS: {"outputTokens": 900, "contextWindow": 1_000_000}})]

    turn = await ticket_turn()

    assert turn.context_window == 1_000_000


async def test_ac3_context_window_is_the_one_of_the_main_model(scripted: type[ScriptedClient]) -> None:
    scripted.messages = [
        answer({"input_tokens": 3}),
        result({
            OPUS: {"outputTokens": 900, "contextWindow": 1_000_000},
            "claude-haiku-5-5": {"outputTokens": 40, "contextWindow": 200_000},
        }),
    ]

    turn = await ticket_turn()

    assert turn.context_window == 1_000_000


@pytest.mark.parametrize("entry", [{"outputTokens": 900}, {"outputTokens": 900, "contextWindow": 0}], ids=["missing", "zero"])
async def test_ac4_context_window_not_given_by_the_cli_is_zero(scripted: type[ScriptedClient], entry: dict[str, int]) -> None:
    scripted.messages = [answer({"input_tokens": 3}), result({OPUS: entry})]

    turn = await ticket_turn()

    assert turn.context_window == 0


# ---- AC-2, AC-3 … AC-8: what the executor does with it --------------------------------------------------------------


@pytest.fixture
def runtime() -> FakeRuntime:
    return FakeRuntime(scripts=[])


@pytest.fixture
async def office(tmp_path: Path, runtime: FakeRuntime) -> AsyncIterator[Office]:
    o = Office(Settings(data_dir=tmp_path / "home", approval_wait_s=0.05, corrective_turns=0), runtime=runtime)
    seed_db(o.settings.db_path)
    await o.open()
    await o.start_notifier()
    yield o
    await o.close()


async def stage_turn(office: Office, runtime: FakeRuntime, tokens: int, window: int = 0, compactions: int = 0) -> tuple[Any, str]:
    """Run the first stage turn of a new ticket whose runtime reports `tokens` of context in a `window`."""
    ticket = await office.tickets.create("Giỏ hàng tính sai tổng", description="x")

    async def work(ctx: TurnCtx) -> TurnResult:
        for _ in range(compactions):
            await ctx.sink("compacted", {"data": {"trigger": "auto"}})
        return TurnResult(status=TurnStatus.COMPLETED, session_id=f"s-{ctx.spec.run_id}", context_tokens=tokens, context_window=window)

    runtime.scripts.append(work)
    await office.stages.start(ticket.id, template="code", by="user")
    await office.scheduler.wait_idle(timeout=20)
    return ticket, runtime.specs[0].run_id


async def context_events(office: Office, run_id: str) -> list[dict[str, Any]]:
    return [e["payload"] for e in await office.runs.events(run_id) if e["kind"] == "context"]


async def fresh_of(office: Office, run_id: str) -> bool:
    [event] = await context_events(office, run_id)
    return event["fresh"]


async def session_kept(office: Office, run_id: str) -> bool:
    row = await office.db.fetchone("SELECT COUNT(*) AS n FROM sessions WHERE session_id = ?", (f"s-{run_id}",))
    return int(row["n"]) == 1


async def context_comments(office: Office, ticket: Any) -> list[str]:
    rows = await office.db.fetchall("SELECT body FROM comments WHERE ticket_id = ? AND body LIKE '🧠 Context%'", (ticket.id,))
    return [r["body"] for r in rows]


async def test_ac2_stage_run_with_a_context_size_records_a_context_event(office: Office, runtime: FakeRuntime) -> None:
    _ticket, run_id = await stage_turn(office, runtime, 50_000)

    [event] = await context_events(office, run_id)

    assert (event["tokens"], event["pct"], event["fresh"]) == (50_000, 25, False)


async def test_ac2_stage_run_without_a_context_size_records_no_context_event(office: Office, runtime: FakeRuntime) -> None:
    _ticket, run_id = await stage_turn(office, runtime, 0)

    events = await context_events(office, run_id)

    assert events == []


async def test_ac3_fill_is_measured_against_the_window_the_runtime_gives(office: Office, runtime: FakeRuntime) -> None:
    _ticket, run_id = await stage_turn(office, runtime, 100_000, window=1_000_000)

    [event] = await context_events(office, run_id)

    assert (event["pct"], "100k/1000k" in event["title"]) == (10, True)


async def test_ac4_fill_without_a_window_from_the_runtime_uses_the_setting(office: Office, runtime: FakeRuntime) -> None:
    office.settings.context_window = 200_000

    _ticket, run_id = await stage_turn(office, runtime, 100_000)

    [event] = await context_events(office, run_id)
    assert event["pct"] == 50


async def test_ac5_context_past_the_token_cap_starts_a_fresh_session(office: Office, runtime: FakeRuntime) -> None:
    office.settings.context_fresh_tokens = 120_000

    ticket, run_id = await stage_turn(office, runtime, 130_000, window=1_000_000)

    assert (await fresh_of(office, run_id), await session_kept(office, run_id), len(await context_comments(office, ticket))) == (True, False, 1)


@pytest.mark.parametrize(("tokens", "fresh"), [(120_000, True), (119_999, False)])
async def test_ac5_token_cap_is_reached_at_exactly_the_cap(office: Office, runtime: FakeRuntime, tokens: int, fresh: bool) -> None:
    office.settings.context_fresh_tokens = 120_000

    _ticket, run_id = await stage_turn(office, runtime, tokens, window=1_000_000)

    assert await fresh_of(office, run_id) is fresh


async def test_ac6_token_cap_of_zero_keeps_the_session_below_the_percent(office: Office, runtime: FakeRuntime) -> None:
    office.settings.context_fresh_pct, office.settings.context_fresh_tokens = 70, 0

    ticket, run_id = await stage_turn(office, runtime, 130_000, window=200_000)

    assert (await fresh_of(office, run_id), await session_kept(office, run_id), await context_comments(office, ticket)) == (False, True, [])


async def test_ac6_token_cap_of_zero_still_starts_fresh_past_the_percent(office: Office, runtime: FakeRuntime) -> None:
    office.settings.context_fresh_pct, office.settings.context_fresh_tokens = 70, 0

    _ticket, run_id = await stage_turn(office, runtime, 1_000_000, window=200_000)

    assert await fresh_of(office, run_id) is True


async def test_ac7_context_past_the_percent_starts_a_fresh_session(office: Office, runtime: FakeRuntime) -> None:
    office.settings.context_fresh_pct = 70

    _ticket, run_id = await stage_turn(office, runtime, 150_000, window=200_000)

    assert await fresh_of(office, run_id) is True


@pytest.mark.parametrize(("tokens", "fresh"), [(140_000, True), (139_800, False)])
async def test_ac7_percent_is_reached_at_exactly_the_percent(office: Office, runtime: FakeRuntime, tokens: int, fresh: bool) -> None:
    office.settings.context_fresh_pct, office.settings.context_fresh_tokens = 70, 0

    _ticket, run_id = await stage_turn(office, runtime, tokens, window=200_000)

    assert await fresh_of(office, run_id) is fresh


async def stats_of(office: Office, run_id: str) -> dict[str, Any]:
    row = await office.db.fetchone("SELECT stats_json FROM runs WHERE id = ?", (run_id,))
    return json.loads(row["stats_json"])


async def test_ac8_run_counts_its_compactions(office: Office, runtime: FakeRuntime) -> None:
    _ticket, run_id = await stage_turn(office, runtime, 0, compactions=2)

    stats = await stats_of(office, run_id)

    assert stats["compactions"] == 2


async def test_ac8_run_without_compaction_counts_zero(office: Office, runtime: FakeRuntime) -> None:
    _ticket, run_id = await stage_turn(office, runtime, 0)

    stats = await stats_of(office, run_id)

    assert stats["compactions"] == 0
