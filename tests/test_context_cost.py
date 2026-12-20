"""AO-48: a build run carries less context (fewer tool definitions, no second copy of an unchanged file) and every run
counts what it spent, even one cut off by a crash or an error."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from mimions.app import Office
from mimions.config import Settings
from mimions.domain.ids import new_id
from mimions.domain.run import Run, RunKind, RunStatus, TurnResult, TurnStatus, Usage
from mimions.domain.work import ProjectAccess
from mimions.engine.executor import TICKET_TOOLS
from mimions.engine.gate import OfficeGate
from mimions.engine.reaper import reap_orphans
from mimions.runtimes.base import GateDecision
from mimions.services import pricing
from mimions.tools import groups
from mimions.tools.atlassian_tools import ATLASSIAN_TOOLS
from mimions.tools.infra_tools import INFRA_TOOLS
from mimions.tools.self_tools import SELF_TOOLS
from mimions.tools.stage_tools import STAGE_TOOLS

from .fakes import FakeRuntime, TurnCtx
from .seed import install_positions, seed_db
from .test_rule_files import gate_given, web_rule


@pytest.fixture
def runtime() -> FakeRuntime:
    return FakeRuntime(scripts=[])


@pytest.fixture
async def office(tmp_path: Path, runtime: FakeRuntime) -> AsyncIterator[Office]:
    o = Office(Settings(data_dir=tmp_path / "home", approval_wait_s=0.05), runtime=runtime)
    seed_db(o.settings.db_path)
    await o.open()
    await o.start_notifier()
    yield o
    await o.close()

# ---- AC-1, AC-2: the tools of a build run ------------------------------------------------------------------------------

BEFORE_BUILD_TOKENS = 7999
BR1_HIDDEN = [
    "stage_switch", "doc_check", "doc_template", "source_skip", "rule_propose", "run_events", "self_improve_skip",
    "ticket_create", "ticket_update", "ticket_links", "change_notify", "ask_user", "list_actors", "skill_save",
    "memory_update", "memory_forget", "source_connections", "source_get", "source_search", "jira_issue", "jira_comment",
    "jira_search", "wiki_page", "wiki_search", "docs_grep", "docs_read", "docs_search", "docs_tree",
]  # fmt: skip


def _every_tool() -> list[Any]:
    """The tools a stage run starts from before its stage filters them (engine/executor.py, run_ticket)."""
    replaced = {t.name for t in INFRA_TOOLS}
    return [t for t in TICKET_TOOLS if t.name not in replaced] + STAGE_TOOLS + ATLASSIAN_TOOLS + INFRA_TOOLS + SELF_TOOLS


def _names(flow: str, stage: str) -> set[str]:
    return {t.name for t in groups.for_stage(_every_tool(), flow, stage, None)}


@pytest.mark.parametrize("flow", ["code", "quick"])
def test_ac1_build_tool_descriptions_are_at_most_70_percent_of_before(flow: str) -> None:
    kept = groups.for_stage(_every_tool(), flow, "build", None)

    tokens = groups.weight(kept)

    assert tokens <= BEFORE_BUILD_TOKENS * 70 // 100


def test_ac1_the_full_list_is_the_one_measured_before() -> None:
    every = _every_tool()

    assert (len(every), groups.weight(every)) == (94, 9297)


@pytest.mark.parametrize("flow", ["code", "quick"])
def test_ac2_build_gets_none_of_the_hidden_tools(flow: str) -> None:
    names = _names(flow, "build")

    assert sorted(names & set(BR1_HIDDEN)) == []


def test_ac2_build_keeps_review_reply_for_its_review_check() -> None:
    names = _names("code", "build")

    assert "review_reply" in names


@pytest.mark.parametrize(("stage", "count"), [("understand", 81), ("plan", 82), ("pr", 82)])
def test_ac2_other_stages_of_the_code_flow_keep_their_tools(stage: str, count: int) -> None:
    names = _names("code", stage)

    assert len(names) == count


def test_ac2_build_of_another_flow_keeps_every_tool() -> None:
    names = _names("research", "build")

    assert {"stage_switch", "ticket_create"} <= names


# ---- AC-3 … AC-6: a Read of an unchanged file, again --------------------------------------------------------------------

SOURCE = "def total(items):\n    return sum(i.price for i in items)\n"


async def _gate(office: Office, tmp_path: Path) -> tuple[OfficeGate, Path]:
    """The real gate of a run on a ticket of a worktree project, and a file in its workspace."""
    folder = tmp_path / "repo"
    folder.mkdir()
    project = await office.projects.create("billing", path=str(folder), access=ProjectAccess.WORKTREE)
    ai = await office.ensure_ai()
    ticket = await office.tickets.create("build", assignee_actor_id=ai.id, project_id=project.id)
    run_id = new_id("run")
    await office.runs.start(Run(id=run_id, actor_id=ai.id, kind=RunKind.TICKET, ticket_id=ticket.id))
    position = await office.org.get_position(ai.position_id)
    gate = OfficeGate(office, ai, position, run_id, folder, ticket_id=ticket.id, ticket_key=ticket.key)
    file = folder / "cart.py"
    file.write_text(SOURCE, encoding="utf-8")
    return gate, file


async def _read(gate: OfficeGate, **args: Any) -> Any:
    return await gate.before_tool("Read", args, None)


async def test_ac3_second_read_of_an_unchanged_file_is_short(office: Office, tmp_path: Path) -> None:
    gate, file = await _gate(office, tmp_path)
    await _read(gate, file_path=str(file))

    second = await _read(gate, file_path=str(file))

    assert second.decision == GateDecision.DENY
    assert "Đã đọc ở lượt 1, chưa đổi" in second.reason
    assert "Gọi lại đúng lệnh này lần nữa nếu cần cả nội dung" in second.reason
    assert "sum(i.price" not in second.reason


async def test_ac3_first_read_runs(office: Office, tmp_path: Path) -> None:
    gate, file = await _gate(office, tmp_path)

    first = await _read(gate, file_path=str(file))

    assert first.decision == GateDecision.ALLOW


async def test_ac3_a_missing_file_is_read_both_times(office: Office, tmp_path: Path) -> None:
    gate, file = await _gate(office, tmp_path)
    missing = str(file.with_name("gone.py"))
    await _read(gate, file_path=missing)

    second = await _read(gate, file_path=missing)

    assert second.decision == GateDecision.ALLOW


async def test_ac4_third_read_after_the_short_answer_runs(office: Office, tmp_path: Path) -> None:
    gate, file = await _gate(office, tmp_path)
    await _read(gate, file_path=str(file))
    await _read(gate, file_path=str(file))

    third = await _read(gate, file_path=str(file))

    assert third.decision == GateDecision.ALLOW


async def test_ac4_fourth_read_is_short_again_naming_the_third(office: Office, tmp_path: Path) -> None:
    gate, file = await _gate(office, tmp_path)
    await _read(gate, file_path=str(file))
    await _read(gate, file_path=str(file))
    await _read(gate, file_path=str(file))

    fourth = await _read(gate, file_path=str(file))

    assert fourth.decision == GateDecision.DENY
    assert "Đã đọc ở lượt 3, chưa đổi" in fourth.reason


async def test_ac5_read_after_the_file_changed_with_the_same_size_runs(office: Office, tmp_path: Path) -> None:
    gate, file = await _gate(office, tmp_path)
    await _read(gate, file_path=str(file))
    file.write_text(SOURCE.replace("price", "pRice"), encoding="utf-8")
    before = file.stat().st_mtime_ns
    os.utime(file, ns=(before + 5_000_000_000, before + 5_000_000_000))

    again = await _read(gate, file_path=str(file))

    assert again.decision == GateDecision.ALLOW


async def test_ac5_read_after_an_edit_that_grew_the_file_runs(office: Office, tmp_path: Path) -> None:
    gate, file = await _gate(office, tmp_path)
    await _read(gate, file_path=str(file))
    file.write_text(SOURCE + "\n\ndef count(items):\n    return len(items)\n", encoding="utf-8")

    again = await _read(gate, file_path=str(file))

    assert again.decision == GateDecision.ALLOW


async def test_ac6_read_of_another_part_of_a_read_file_runs(office: Office, tmp_path: Path) -> None:
    gate, file = await _gate(office, tmp_path)
    await _read(gate, file_path=str(file))

    part = await _read(gate, file_path=str(file), offset=10, limit=20)

    assert part.decision == GateDecision.ALLOW


async def test_ac6_same_part_twice_is_short(office: Office, tmp_path: Path) -> None:
    gate, file = await _gate(office, tmp_path)
    await _read(gate, file_path=str(file), offset=10, limit=20)

    again = await _read(gate, file_path=str(file), offset=10, limit=20)

    assert again.decision == GateDecision.DENY


async def test_ac6_part_one_line_further_runs(office: Office, tmp_path: Path) -> None:
    gate, file = await _gate(office, tmp_path)
    await _read(gate, file_path=str(file), offset=10, limit=20)

    moved = await _read(gate, file_path=str(file), offset=11, limit=20)

    assert moved.decision == GateDecision.ALLOW


async def test_ac3_read_after_the_context_was_compacted_runs(office: Office, runtime: FakeRuntime) -> None:
    ticket = await office.tickets.create("Giỏ hàng tính sai tổng", description="x")
    decisions: list[GateDecision] = []

    async def compacting(ctx: TurnCtx) -> TurnResult:
        file = Path(ctx.spec.cwd) / "cart.py"
        file.write_text(SOURCE, encoding="utf-8")
        await ctx.tool("Read", {"file_path": str(file)})
        await ctx.sink("compacted", {})
        decisions.append(await ctx.tool("Read", {"file_path": str(file)}))
        return TurnResult(status=TurnStatus.COMPLETED, session_id=f"s-{ctx.spec.run_id}")

    runtime.scripts.append(compacting)
    await office.stages.start(ticket.id, template="code", by="user")
    await office.scheduler.wait_idle(timeout=20)

    assert decisions == [GateDecision.ALLOW]


# ---- AC-7 … AC-9: a run cut off keeps what it spent ---------------------------------------------------------------------

REPORTED = {"input_tokens": 1200, "output_tokens": 300, "cache_read_tokens": 50_000, "cache_write_tokens": 0}
OPUS_COST = 0.0208  # 1200 × 4 + 300 × 20 + 50 000 × 0,20 per million


async def _build_run(office: Office, model: str = "claude-opus-5-5") -> tuple[Any, str]:
    """A ticket in build with a running run of its stage, the way the executor starts one."""
    await install_positions(office)
    actor = await office.org.hire((await office.org.find_position("writer")).id, "Lan")
    ticket = await office.tickets.create("Giỏ hàng tính sai tổng", description="x")
    await office.db.execute("UPDATE tickets SET stage = 'build', stage_template = 'code', status = 'in_progress' WHERE id = ?", (ticket.id,))
    stage_run = await office.stages.ensure_run(await office.tickets.get(ticket.id))
    run_id = new_id("run")
    await office.runs.start(Run(id=run_id, actor_id=actor.id, kind=RunKind.TICKET, ticket_id=ticket.id))
    await office.db.execute("UPDATE runs SET stage_run_id = ? WHERE id = ?", (stage_run.id, run_id))
    await office.runs.set_model(run_id, model)
    return await office.tickets.get(ticket.id), run_id


def _token_counts(usage: Any) -> dict[str, int]:
    return {k: getattr(usage, k) for k in REPORTED}


async def test_ac7_reaped_run_keeps_the_tokens_it_reported(office: Office) -> None:
    _ticket, run_id = await _build_run(office)
    await office.runs.event(run_id, "usage", REPORTED)

    await reap_orphans(office)

    run = await office.runs.get(run_id)
    assert _token_counts(run.usage) == REPORTED


async def test_ac7_reaped_run_without_tokens_costs_nothing(office: Office) -> None:
    ticket, run_id = await _build_run(office)

    await reap_orphans(office)

    run = await office.runs.get(run_id)
    stage_run = await office.stages.current_run(ticket)
    assert (run.usage.total(), run.cost_usd, stage_run.cost_usd, stage_run.usage.get("input_tokens", 0)) == (0, 0.0, 0.0, 0)


async def test_ac9_reaped_opus_run_costs_its_tokens_at_the_table_price(office: Office) -> None:
    _ticket, run_id = await _build_run(office)
    await office.runs.event(run_id, "usage", REPORTED)

    await reap_orphans(office)

    run = await office.runs.get(run_id)
    assert run.cost_usd == pytest.approx(OPUS_COST)


async def test_ac9_reaped_run_counts_on_its_stage_run(office: Office) -> None:
    ticket, run_id = await _build_run(office)
    await office.runs.event(run_id, "usage", REPORTED)

    await reap_orphans(office)

    stage_run = await office.stages.current_run(ticket)
    assert (stage_run.cost_usd, stage_run.usage["cache_read_tokens"]) == (pytest.approx(OPUS_COST), 50_000)


async def test_ac9_reaped_run_counts_on_the_ticket_budget(office: Office) -> None:
    ticket, run_id = await _build_run(office)
    await office.runs.event(run_id, "usage", REPORTED)

    await reap_orphans(office)

    budget = await office.budget.state(ticket)
    assert (budget["spent_usd"], budget["stage_spent_usd"]) == (pytest.approx(OPUS_COST), pytest.approx(OPUS_COST))


def test_ac9_estimate_of_a_million_of_each_kind_on_opus_5_5() -> None:
    usage = Usage(input_tokens=1_000_000, output_tokens=1_000_000, cache_read_tokens=1_000_000, cache_write_tokens=1_000_000, model="claude-opus-5-5")

    cost = pricing.estimate(usage)

    assert cost == pytest.approx(32.20)  # the cache write at the 1-hour rate since AO-77 (TC-24)


def test_ao77_ac10_cache_write_not_split_costs_the_1_hour_rate() -> None:
    usage = Usage(cache_write_tokens=1_000_000, model="claude-opus-5-5")

    cost = pricing.estimate(usage)

    assert cost == pytest.approx(8.00)  # TC-23


def test_ao77_ac10_no_cache_write_adds_nothing() -> None:
    usage = Usage(input_tokens=1_000_000, model="claude-opus-5-5")

    cost = pricing.estimate(usage)

    assert cost == pytest.approx(4.00)  # TC-32


def test_ao77_ac10_model_without_a_price_costs_nothing() -> None:
    usage = Usage(cache_write_tokens=1_000_000, model="kiro")

    cost = pricing.estimate(usage)

    assert cost == 0.0  # TC-32


def test_ao77_ac11_cache_write_reported_as_5_minutes_costs_the_5_minute_rate() -> None:
    usage = Usage(cache_write_tokens=1_000_000, cache_write_5m_tokens=1_000_000, model="claude-opus-5-5")

    cost = pricing.estimate(usage)

    assert cost == pytest.approx(5.00)  # TC-25


def test_ao77_ac11_cache_write_partly_5_minutes_prices_each_part_at_its_rate() -> None:
    usage = Usage(cache_write_tokens=1_000_000, cache_write_5m_tokens=400_000, model="claude-opus-5-5")

    cost = pricing.estimate(usage)

    assert cost == pytest.approx(6.80)  # TC-26: 0,4 × 5 + 0,6 × 8


def test_ao77_ac11_sdk_usage_keeps_the_5_minute_cache_write() -> None:
    raw = {"cache_creation_input_tokens": 1500, "cache_creation": {"ephemeral_5m_input_tokens": 1200, "ephemeral_1h_input_tokens": 300}}

    usage = Usage.from_sdk(raw)

    assert (usage.cache_write_tokens, usage.cache_write_5m_tokens) == (1500, 1200)  # TC-27


def test_ao77_ac11_sdk_usage_without_cache_creation_has_no_5_minute_write() -> None:
    usage = Usage.from_sdk({"cache_creation_input_tokens": 1500})

    assert usage.cache_write_5m_tokens == 0  # TC-27


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("opus", pricing.PRICES[("opus", "5.5")]),
        ("sonnet", pricing.PRICES[("sonnet", "5.5")]),
        ("haiku", pricing.PRICES[("haiku", "5.5")]),
        ("claude-sonnet-5", pricing.PRICES[("sonnet", "5")]),
        ("claude-fable-5-1", pricing.PRICES[("fable", "5.1")]),
        ("claude-opus-5-20261001", pricing.PRICES[("opus", "5")]),
        ("kiro", None),
        ("kiro:claude-sonnet-5", None),
        ("claude-opus-4-1", None),
    ],
)
def test_ac9_price_of_a_model_by_id_or_alias(model: str, expected: Any) -> None:
    price = pricing.price_of(model)

    assert price == expected


def test_ac9_model_not_in_the_table_costs_nothing() -> None:
    usage = Usage(input_tokens=5000, output_tokens=800, model="kiro")

    cost = pricing.estimate(usage)

    assert cost == 0.0


async def _failed_run(office: Office, ticket_id: int) -> Any:
    await office.scheduler.wait_idle(timeout=20)
    runs = await office.runs.for_ticket(ticket_id)
    return next(r for r in runs if r.status == RunStatus.FAILED)


async def test_ac8_run_whose_runtime_raises_keeps_the_tokens_it_reported(office: Office, runtime: FakeRuntime) -> None:
    ticket = await office.tickets.create("Giỏ hàng tính sai tổng", description="x")

    async def broken(ctx: TurnCtx) -> TurnResult:
        await ctx.sink("usage", REPORTED)
        raise RuntimeError("claude process exited with code 1")

    runtime.scripts.append(broken)
    await office.stages.start(ticket.id, template="code", by="user")

    run = await _failed_run(office, ticket.id)
    assert _token_counts(run.usage) == REPORTED


async def test_ac8_run_that_raises_on_the_reminder_turn_counts_both_turns_once(office: Office, runtime: FakeRuntime) -> None:
    ticket = await office.tickets.create("Giỏ hàng tính sai tổng", description="x")

    async def first(ctx: TurnCtx) -> TurnResult:
        await ctx.sink("usage", _tokens_of(1000))
        return TurnResult(status=TurnStatus.COMPLETED, session_id="s", usage=Usage(input_tokens=1000))

    async def reminder(ctx: TurnCtx) -> TurnResult:
        await ctx.sink("usage", _tokens_of(400))
        raise RuntimeError("claude process exited with code 1")

    runtime.scripts.extend([first, reminder])
    await office.stages.start(ticket.id, template="code", by="user")

    run = await _failed_run(office, ticket.id)
    stage = await office.stages.status(ticket.id)
    assert (run.usage.input_tokens, stage["usage"]["input_tokens"]) == (1400, 1400)


async def test_ac8_run_whose_runtime_returns_an_error_without_tokens_keeps_the_reported_ones(office: Office, runtime: FakeRuntime) -> None:
    ticket = await office.tickets.create("Giỏ hàng tính sai tổng", description="x")

    async def cut(ctx: TurnCtx) -> TurnResult:
        await ctx.sink("text", {"text": "Sửa hàm total trong cart.py"})  # it worked: an error then is not retried
        await ctx.sink("usage", REPORTED)
        return TurnResult(status=TurnStatus.ERROR, error="no result from Claude", usage=Usage(model="claude-opus-5-5"))

    runtime.scripts.append(cut)
    await office.stages.start(ticket.id, template="code", by="user")

    run = await _failed_run(office, ticket.id)
    assert _token_counts(run.usage) == REPORTED


def _tokens_of(input_tokens: int) -> dict[str, int]:
    return {"input_tokens": input_tokens, "output_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0}


# ---- AC-10, AC-11: what the team rules weigh ----------------------------------------------------------------------------

RULES_HEAD = "# Team rules in effect for this stage\n"


async def _first_stage_turn(office: Office, runtime: FakeRuntime) -> tuple[str, str]:
    """The run id and system prompt of the first stage turn of a new ticket."""
    ticket = await office.tickets.create("Giỏ hàng tính sai tổng", description="x")

    async def work(ctx: TurnCtx) -> TurnResult:
        return TurnResult(status=TurnStatus.COMPLETED, session_id=f"s-{ctx.spec.run_id}")

    runtime.scripts.append(work)
    await office.stages.start(ticket.id, template="code", by="user")
    await office.scheduler.wait_idle(timeout=20)
    return runtime.specs[0].run_id, runtime.specs[0].system_prompt


async def _sizes(office: Office, run_id: str) -> list[str]:
    return [e["payload"]["title"] for e in await office.runs.events(run_id) if e["kind"] == "rules_size"]


async def test_ac10_stage_run_says_how_many_tokens_its_rules_take(office: Office, runtime: FakeRuntime) -> None:
    await office.rules.propose(title="Tên hàm snake_case", body="Hàm và biến đặt tên snake_case.", kind="guideline", spec={}, by="user", activate=True)
    await office.rules.propose(title="Không print", body="Log bằng logging, không dùng print.", kind="guideline", spec={}, by="user", activate=True)

    run_id, system = await _first_stage_turn(office, runtime)

    start = system.index(RULES_HEAD)
    rules = system[start : system.index("\n\n# Current stage:", start)]
    assert await _sizes(office, run_id) == [f"Rules của stage understand: {len(rules) // 4} token"]


async def test_ac10_stage_run_without_rules_has_no_size_line(office: Office, runtime: FakeRuntime) -> None:
    run_id, system = await _first_stage_turn(office, runtime)

    sizes = await _sizes(office, run_id)

    assert (RULES_HEAD in system, sizes) == (False, [])


async def test_ac11_path_rule_note_says_how_many_tokens_it_takes(office: Office, tmp_path: Path) -> None:
    gate, _folder = await gate_given(office, tmp_path, [web_rule()])

    note = await gate.after_tool("Read", {"file_path": "src/web/app.py"}, "ok")

    assert await _sizes(office, gate.run_id) == [f"Rules theo đường dẫn cho src/web/app.py: {len(note) // 4} token"]


async def test_ac11_second_read_of_the_file_adds_no_size_line(office: Office, tmp_path: Path) -> None:
    gate, _folder = await gate_given(office, tmp_path, [web_rule()])
    await gate.after_tool("Read", {"file_path": "src/web/app.py"}, "ok")

    await gate.after_tool("Read", {"file_path": "src/web/app.py"}, "ok")

    assert len(await _sizes(office, gate.run_id)) == 1
