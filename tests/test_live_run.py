"""AO-16: while a run goes, people see which tool it waits for and how long, the tokens it has spent so far, and a short
line of what it is doing on the board; the AI is told to think in the language of the page."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock, ToolUseBlock

from mimions.app import Office
from mimions.domain.org import Actor, Position
from mimions.domain.run import Run, RunKind, RunStatus, TurnResult, TurnStatus, Usage
from mimions.engine import activity as activity_mod
from mimions.engine import context
from mimions.engine.activity import ActivityTracker, doing
from mimions.runtimes.base import TurnSpec
from mimions.runtimes.claude_sdk import ClaudeSdkRuntime, _TurnState

from .fakes import FakeRuntime, TurnCtx
from .seed import install_positions
from .test_prompt_pack import _system
from .test_quality import office, runtime  # noqa: F401  (fixtures)
from .test_web import HEADERS, login  # noqa: F401
from .test_web_team import office_client  # noqa: F401  (fixture)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Each tool start reads the next of these times."""
    times = [f"2026-12-19T09:{m:02d}:00+00:00" for m in range(60)]
    it = iter(times)
    monkeypatch.setattr(activity_mod, "utcnow", lambda: next(it))
    return times


def _use(tracker: ActivityTracker, run: str, tool: str, call: str, **args: Any) -> None:
    tracker.classify(run, "tool_use", {"tool": tool, "input": args, "id": call})


# ---- AC-4, AC-5: the tool a run waits for ------------------------------------------------------------------------------


def test_ac4_waiting_is_the_oldest_tool_without_a_result(clock: list[str]) -> None:
    tracker = ActivityTracker()
    _use(tracker, "r", "mcp__office__code_outline", "c1", path="a.py")
    _use(tracker, "r", "Grep", "c2", pattern="def (can_ir")
    assert tracker.waiting("r") == {"tool": "code_outline", "since": clock[0], "call_id": "c1"}


def test_ac4_waiting_none_without_a_tool() -> None:
    tracker = ActivityTracker()
    assert tracker.waiting("r") is None


def test_ac4_waiting_is_the_tool_itself_when_alone(clock: list[str]) -> None:
    tracker = ActivityTracker()
    _use(tracker, "r", "Grep", "c1", pattern="x")
    assert tracker.waiting("r") == {"tool": "Grep", "since": clock[0], "call_id": "c1"}


def test_ac4_waiting_of_another_run_is_none(clock: list[str]) -> None:
    tracker = ActivityTracker()
    _use(tracker, "r", "Grep", "c1", pattern="x")
    assert tracker.waiting("other") is None


def test_ac5_a_result_moves_waiting_to_the_next_tool(clock: list[str]) -> None:
    tracker = ActivityTracker()
    _use(tracker, "r", "code_outline", "c1", path="a.py")
    _use(tracker, "r", "Grep", "c2", pattern="x")
    tracker.classify("r", "tool_result", {"id": "c1", "text": "ok"})
    assert tracker.waiting("r") == {"tool": "Grep", "since": clock[1], "call_id": "c2"}


def test_ac5_the_last_result_leaves_no_tool_waiting(clock: list[str]) -> None:
    tracker = ActivityTracker()
    _use(tracker, "r", "code_outline", "c1", path="a.py")
    _use(tracker, "r", "Grep", "c2", pattern="x")
    tracker.classify("r", "tool_result", {"id": "c1", "text": "ok"})
    tracker.classify("r", "tool_result", {"id": "c2", "text": "Found 1"})
    assert tracker.waiting("r") is None


def test_ac3_stage_complete_waiting_for_its_checks_is_no_tool_wait(clock: list[str]) -> None:
    tracker = ActivityTracker()
    _use(tracker, "r", "mcp__office__stage_complete", "c1", summary="xong")
    assert tracker.waiting("r") is None


@pytest.mark.parametrize(
    ("tool", "args"),
    [("Grep", {"pattern": "x"}), ("Read", {"file_path": "a"}), ("Bash", {"command": "pytest"}), ("Edit", {"file_path": "a"}), ("doc_put", {"key": "plan"})],
)
def test_ac1_every_tool_line_names_its_tool(tool: str, args: dict[str, Any]) -> None:
    tracker = ActivityTracker()
    line = tracker.classify("r", "tool_use", {"tool": tool, "input": args, "id": "c1"})
    assert line is not None
    assert line.fields["tool"] == tool


# ---- AC-10, AC-11: the short line of what the run is doing -----------------------------------------------------------


def _act(tool: str, **args: Any) -> dict[str, Any]:
    line = activity_mod.describe_call(tool, args)
    assert line is not None
    return line.model_dump()


STEPS_1_OF_4 = [{"text": "a", "done": True}, {"text": "b", "done": False}, {"text": "c", "done": False}, {"text": "d", "done": False}]


def test_ac10_search_with_a_checklist_says_the_next_step_not_the_pattern() -> None:
    line = doing(_act("Grep", pattern="def (can_ir"), STEPS_1_OF_4)
    assert line == "đang tìm trong code · bước 2/4"
    assert "can_ir" not in line


@pytest.mark.parametrize(("done", "expected"), [(0, " · bước 1/4"), (3, " · bước 4/4")])
def test_ac10_step_number_is_the_one_being_worked_on(done: int, expected: str) -> None:
    steps = [{"text": str(i), "done": i < done} for i in range(4)]
    assert doing(_act("Read", file_path="a.py"), steps) == "đang đọc" + expected


def test_ac11_without_a_checklist_only_the_phrase() -> None:
    assert doing({"kind": "search", "title": "Tìm `x`", "fields": {"tool": "Grep"}}, []) == "đang tìm trong code"


CASES = [
    ("read", _act("Read", file_path="a.py"), "đang đọc"),
    ("search", _act("Grep", pattern="x"), "đang tìm trong code"),
    ("source", _act("WebFetch", url="https://x.dev"), "đang tra nguồn"),
    ("edit", _act("Edit", file_path="a.py", old_string="a", new_string="b"), "đang sửa file"),
    ("command test", _act("Bash", command="pytest -q tests"), "đang chạy test"),
    ("command", _act("Bash", command="git commit -m x"), "đang chạy lệnh"),
    ("check", {"kind": "check", "title": "Office đang chạy check repo:test", "status": "running", "fields": {"id": "repo:test"}}, "office đang chạy check"),
    ("doc_put", _act("doc_put", key="plan"), "đang viết tài liệu"),
    ("dossier_update", _act("dossier_update", section="qa"), "đang viết tài liệu"),
    ("question", _act("ask_human", question="?"), "đang hỏi người"),
    ("other office tool", _act("ticket_comment", body="x"), "đang suy nghĩ"),
    ("narration", {"kind": "narration", "title": "Đọc code", "fields": {}}, "đang suy nghĩ"),
    ("nothing yet", None, "đang suy nghĩ"),
]


@pytest.mark.parametrize(("name", "act", "phrase"), CASES, ids=[c[0] for c in CASES])
def test_ac11_each_kind_has_its_phrase(name: str, act: dict[str, Any] | None, phrase: str) -> None:
    assert doing(act, []) == phrase


@pytest.mark.parametrize(
    ("command", "phrase"),
    [
        ("pytest -q", "đang chạy test"),
        ("uv run pytest tests/test_a.py", "đang chạy test"),
        ("cd web && npm test", "đang chạy test"),
        ("py -m pytest -k ac1", "đang chạy test"),
        ("git commit -m 'pytest later'", "đang chạy lệnh"),
        ("ruff check .", "đang chạy lệnh"),
    ],
)
def test_ac11_test_commands_are_told_apart(command: str, phrase: str) -> None:
    assert doing(_act("Bash", command=command), []) == phrase


def test_ac11_no_step_part_when_the_checklist_is_done() -> None:
    steps = [{"text": str(i), "done": True} for i in range(4)]
    assert doing(_act("Grep", pattern="x"), steps) == "đang tìm trong code"


# ---- AC-4, AC-10: /api/board -------------------------------------------------------------------------------------------


def test_ac4_ac10_board_item_has_waiting_and_doing(office_client, clock: list[str]) -> None:  # noqa: F811
    office, c = office_client
    login(c)

    async def prepare() -> str:
        ticket = await office.tickets.create("Theo dõi", description="x")
        await office.db.execute("UPDATE tickets SET stage = 'build', stage_template = 'code', status = 'in_progress' WHERE id = ?", (ticket.id,))
        srun = await office.stages.ensure_run(await office.tickets.get(ticket.id))
        await office.stages.set_steps(srun.id, ["a", "b", "c", "d"])
        await office.stages.step_done(srun.id, 1)
        actor = await office.org.hire((await office.org.find_position("writer")).id, "Lan")
        run = await office.runs.start(Run(id="run_board", actor_id=actor.id, kind=RunKind.TICKET, ticket_id=ticket.id))
        await office.runs.event(run.id, "tool_use", {"tool": "mcp__office__code_outline", "input": {"path": "a.py"}, "id": "c1"})
        await office.runs.event(run.id, "tool_use", {"tool": "Grep", "input": {"pattern": "def (can_ir"}, "id": "c2"})
        return ticket.key

    key = c.portal.call(prepare)
    item = next(t for t in c.get("/api/board?viewer=user").json()["tickets"] if t["ticket"] == key)
    assert item["waiting"] == {"tool": "code_outline", "since": clock[0], "call_id": "c1"}
    assert item["doing"] == "đang tìm trong code · bước 2/4"


# ---- AC-6, AC-7: tokens of each message of the CLI ---------------------------------------------------------------------


class _Client:
    def __init__(self, messages: list[Any]) -> None:
        self.messages = messages

    async def query(self, prompt: str) -> None:
        return None

    async def receive_response(self):
        for m in self.messages:
            yield m


def _usage(i: int = 100, o: int = 20, read: int = 1000, write: int = 50) -> dict[str, int]:
    return {"input_tokens": i, "output_tokens": o, "cache_read_input_tokens": read, "cache_creation_input_tokens": write}


def _msg(message_id: str | None, usage: dict[str, int] | None, *, parent: str | None = None, block: Any = None) -> AssistantMessage:
    return AssistantMessage([block or TextBlock("x")], model="m", parent_tool_use_id=parent, usage=usage, message_id=message_id)


async def _consume(messages: list[Any]) -> list[dict[str, Any]]:
    seen: list[tuple[str, dict[str, Any]]] = []

    async def sink(kind: str, payload: dict[str, Any]) -> None:
        seen.append((kind, payload))

    spec = TurnSpec(run_id="r", prompt="p", cwd=Path.cwd(), system_prompt="s", model="m", tools=[])
    await ClaudeSdkRuntime()._consume(_Client(messages), spec, sink, _TurnState())  # type: ignore[arg-type]
    return [p for k, p in seen if k == "usage"]


def _total(u: dict[str, int]) -> int:
    return sum(u.get(k, 0) for k in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens"))


async def test_ac6_a_message_with_usage_sends_its_tokens() -> None:
    usage = await _consume([_msg("m1", _usage())])
    assert usage == [{"input_tokens": 100, "output_tokens": 20, "cache_read_tokens": 1000, "cache_write_tokens": 50, "cache_write_5m_tokens": 0}]
    assert _total(usage[0]) == 1170


async def test_ac6_a_message_without_usage_or_id_sends_nothing() -> None:
    result = ResultMessage("success", 1, 1, False, 1, "s", usage={"input_tokens": 3, "output_tokens": 2}, result="x")
    assert await _consume([_msg(None, _usage()), _msg("m1", None), result]) == []


async def test_ac7_blocks_of_one_message_are_counted_once() -> None:
    blocks = [TextBlock("a"), ToolUseBlock("t1", "Grep", {"pattern": "x"}), ToolUseBlock("t2", "Read", {"file_path": "a"})]
    usage = await _consume([_msg("m1", _usage(), block=b) for b in blocks])
    assert sum(_total(u) for u in usage) == 1170


async def test_ac7_only_the_growth_of_one_message_and_never_a_subagent() -> None:
    usage = await _consume([_msg("m1", _usage(o=5)), _msg("m1", _usage(o=20)), _msg("s1", _usage(), parent="tool_x"), _msg("m2", _usage(10, 1, 0, 0))])
    assert [_total(u) for u in usage] == [1155, 15, 11]


# ---- AC-6, AC-8, AC-9: the tokens of the running run on the stage -------------------------------------------------------


async def _running(office: Office, *, purpose: str | None = None) -> tuple[int, str]:  # noqa: F811
    await install_positions(office)
    actor = await office.org.hire((await office.org.find_position("writer")).id, "Lan")
    ticket = await office.tickets.create("Token", description="x")
    await office.db.execute("UPDATE tickets SET stage = 'build', stage_template = 'code', status = 'in_progress' WHERE id = ?", (ticket.id,))
    await office.stages.ensure_run(await office.tickets.get(ticket.id))
    run = await office.runs.start(Run(id=f"run_{purpose or 'ai'}", actor_id=actor.id, kind=RunKind.TICKET, ticket_id=ticket.id))
    if purpose:
        await office.db.execute("UPDATE runs SET purpose = ? WHERE id = ?", (purpose, run.id))
    return ticket.id, run.id


def _tokens(n: int, **more: int) -> dict[str, int]:
    return {"input_tokens": n, "output_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0, **more}


async def test_ac6_usage_event_adds_up_on_the_run_and_goes_on_the_bus(office: Office) -> None:  # noqa: F811
    _ticket_id, run_id = await _running(office)
    async with office.bus.subscribe() as queue:
        await office.runs.event(run_id, "usage", _tokens(100, output_tokens=20))
        await office.runs.event(run_id, "usage", _tokens(30))
        published = [queue.get_nowait() for _ in range(queue.qsize())]
    run = await office.runs.get(run_id)
    assert run is not None and run.usage.input_tokens == 130 and run.usage.output_tokens == 20
    live = [e.data for e in published if e.kind == "run.usage"]
    assert [d["delta"]["input_tokens"] for d in live] == [100, 30] and live[-1]["usage"]["input_tokens"] == 130
    assert not [e for e in published if e.kind == "run.event"]
    assert await office.runs.events(run_id) == []


async def test_ac8_reloading_shows_the_tokens_of_the_running_run(office: Office) -> None:  # noqa: F811
    ticket_id, run_id = await _running(office)
    await office.runs.event(run_id, "usage", _tokens(100_000, cache_read_tokens=20_000))
    usage = (await office.stages.status(ticket_id))["usage"]
    assert _total(usage) == 120_000


async def test_ac8_a_review_run_does_not_count_on_the_stage(office: Office) -> None:  # noqa: F811
    ticket_id, run_id = await _running(office, purpose="reviewer")
    await office.runs.event(run_id, "usage", _tokens(5_000))
    assert _total((await office.stages.status(ticket_id))["usage"]) == 0


async def test_ac6_the_bus_names_a_review_run_so_the_page_skips_it(office: Office) -> None:  # noqa: F811
    _ticket_id, run_id = await _running(office, purpose="reviewer")
    async with office.bus.subscribe() as queue:
        await office.runs.event(run_id, "usage", _tokens(5_000))
        published = [queue.get_nowait() for _ in range(queue.qsize())]
    assert [e.data["purpose"] for e in published if e.kind == "run.usage"] == ["reviewer"]


# ---- AO-46: the tokens of the whole ticket, in the same runs as its cost ------------------------------------------------


async def _review_run(office: Office, ticket_id: int) -> str:  # noqa: F811
    actor = await office.org.hire((await office.org.find_position("writer")).id, "Minh")
    run = await office.runs.start(Run(id="run_reviewer", actor_id=actor.id, kind=RunKind.TICKET, ticket_id=ticket_id))
    await office.db.execute("UPDATE runs SET purpose = 'reviewer' WHERE id = ?", (run.id,))
    return run.id


async def test_ao46_ac1_ticket_tokens_keep_earlier_stages_when_the_current_stage_has_none(office: Office) -> None:  # noqa: F811
    ticket_id, run_id = await _running(office)
    await office.runs.finish(run_id, RunStatus.SUCCEEDED, usage=Usage(input_tokens=40_000, cache_read_tokens=2_000), cost_usd=1.2)
    await office.db.execute("UPDATE tickets SET stage = 'pr' WHERE id = ?", (ticket_id,))
    await office.stages.ensure_run(await office.tickets.get(ticket_id))

    status = await office.stages.status(ticket_id)

    assert _total(status["usage"]) == 0
    assert _total(status["ticket_usage"]) == 42_000


async def test_ao46_ac2_ticket_tokens_add_review_runs_like_the_budget_does(office: Office) -> None:  # noqa: F811
    ticket_id, run_id = await _running(office)
    review_id = await _review_run(office, ticket_id)
    await office.runs.finish(run_id, RunStatus.SUCCEEDED, usage=Usage(input_tokens=30_000), cost_usd=1.5)
    await office.runs.finish(review_id, RunStatus.SUCCEEDED, usage=Usage(input_tokens=8_000), cost_usd=0.25)

    ticket_usage = (await office.stages.status(ticket_id))["ticket_usage"]
    budget = await office.budget.state(await office.tickets.get(ticket_id))

    assert _total(ticket_usage) == 38_000
    assert ticket_usage["cost_usd"] == budget["spent_usd"] == 1.75


async def test_ao46_ac3_a_running_review_run_counts_on_the_ticket_after_a_reload(office: Office) -> None:  # noqa: F811
    ticket_id, run_id = await _running(office, purpose="reviewer")
    await office.runs.event(run_id, "usage", _tokens(5_000))

    status = await office.stages.status(ticket_id)

    assert _total(status["ticket_usage"]) == 5_000


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_ac1_ac2_ac3_ac5_ac6_ac13_page_functions_pass_their_node_tests() -> None:
    script = Path(__file__).parent / "js" / "live.test.mjs"
    done = subprocess.run(["node", "--test", str(script)], capture_output=True, text=True, encoding="utf-8")
    assert done.returncode == 0, done.stdout + done.stderr


async def test_ac9_take_live_returns_the_tokens_counted_during_the_turn(office: Office) -> None:  # noqa: F811
    _ticket_id, run_id = await _running(office)
    await office.runs.event(run_id, "usage", _tokens(500))
    taken = await office.runs.take_live(run_id)
    assert taken.input_tokens == 500


async def test_ac9_live_tokens_are_gone_once_taken(office: Office) -> None:  # noqa: F811
    _ticket_id, run_id = await _running(office)
    await office.runs.event(run_id, "usage", _tokens(500))
    await office.runs.take_live(run_id)
    again = await office.runs.take_live(run_id)
    assert again.input_tokens == 0


async def test_ac9_end_of_turn_replaces_the_live_tokens_with_the_final_ones(office: Office) -> None:  # noqa: F811
    ticket_id, run_id = await _running(office)
    await office.runs.event(run_id, "usage", _tokens(500))
    srun = await office.stages.current_run(await office.tickets.get(ticket_id))
    await office.runs.take_live(run_id)
    await office.stages.add_usage(srun.id, Usage(input_tokens=700), 0.0, None)  # type: ignore[union-attr]
    assert _total((await office.stages.status(ticket_id))["usage"]) == 700


async def test_ac9_a_whole_turn_counts_its_final_tokens_once(office: Office, runtime: FakeRuntime) -> None:  # noqa: F811
    ticket = await office.tickets.create("Token", description="x")
    during: list[int] = []

    async def work(ctx: TurnCtx) -> TurnResult:
        await ctx.sink("usage", _tokens(300_000))
        await ctx.sink("usage", _tokens(400_000))
        during.append(_total((await office.stages.status(ticket.id))["usage"]))
        return TurnResult(status=TurnStatus.COMPLETED, session_id="s", usage=Usage(input_tokens=709_300))

    runtime.scripts.append(work)
    await office.stages.start(ticket.id, template="code", by="user")
    await office.scheduler.wait_idle(timeout=20)
    assert during == [700_000]
    final = _total((await office.runs.for_ticket(ticket.id))[0].usage.model_dump())
    assert 709_300 <= final < 710_000  # plus the office's reminder turn of the fake runtime, never the 700k again
    assert _total((await office.stages.status(ticket.id))["usage"]) == final


# ---- AC-12: think in the language of the page --------------------------------------------------------------------------


def test_ac12_stage_prompt_asks_to_think_in_the_language() -> None:
    assert "Think in Vietnamese" in _system("code", False)


def test_ac12_ticket_and_chat_prompt_asks_to_think_in_the_language() -> None:
    prompt = context.system_prompt(Position(id="p", name="dev", title="Dev"), Actor(id="a", position_id="p", name="Lan"), language="Vietnamese")
    assert "Think in Vietnamese" in prompt
