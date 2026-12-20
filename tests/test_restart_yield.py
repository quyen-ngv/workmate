"""AO-83: after a merge to the office's own code the runs in progress stop at their next tool call (their session kept for
the turn after the restart) instead of the office waiting for them to end; past `restart_yield_min` the ones still in a
tool are cut, but never in a check, a git command that writes or a merge (Owner's direction CD-1)."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from minions.app import Office
from minions.config import Settings
from minions.domain.run import TurnResult, TurnStatus
from minions.domain.work import ProjectAccess, TicketStatus
from minions.engine.executor import YIELD_NOTE
from minions.runtimes.base import GateDecision
from minions.services import selfimprove
from minions.services.restart import CUT_NOTE
from minions.services.selfimprove import RESTART_EXIT, SUPERVISED_ENV

from .fakes import FakeRuntime, TurnCtx
from .seed import build_repo, git, install_positions, seed_db

START = 1_800_000_000.0  # the fake clock's first reading (seconds)
LIMIT_S = 5 * 60  # restart_yield_min by default


class FakeClock:
    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> float:
        return self.now


class StepScript:
    """One turn of a run: it may start a tool call that has no result yet (`open_tool`), then waits until the test
    lets it go, ends that call and asks for the next one; a held-back call ends the turn, as the AI is told to."""

    def __init__(self, open_tool: tuple[str, dict] | None = None) -> None:
        self.open_tool = open_tool
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.next_call: GateDecision | None = None

    async def __call__(self, ctx: TurnCtx) -> TurnResult:
        if self.open_tool is not None:
            await ctx.sink("tool_use", {"tool": self.open_tool[0], "input": self.open_tool[1], "id": "call-1"})
        self.started.set()
        await self.release.wait()
        if self.open_tool is not None:
            await ctx.sink("tool_result", {"id": "call-1", "text": "ok", "error": False})
        self.next_call = await ctx.tool("Read", {"file_path": str(ctx.spec.cwd / "README.md")})
        return TurnResult(status=TurnStatus.COMPLETED, session_id="sess-before-restart")


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@dataclass
class StepRuntime(FakeRuntime):
    steps: list[StepScript] = field(default_factory=list)  # the turns started, let go when the test ends


@pytest.fixture
def runtime() -> StepRuntime:
    return StepRuntime(scripts=[])


@pytest.fixture
async def office(tmp_path, monkeypatch, runtime, clock) -> AsyncIterator[Office]:
    repo = build_repo(tmp_path / "code", {"src/minions/app.py": "VERSION = 1\n"})
    monkeypatch.setattr(selfimprove, "code_root", lambda: repo)
    monkeypatch.setenv(SUPERVISED_ENV, "1")
    o = Office(Settings(data_dir=tmp_path / "home", approval_wait_s=0.05, ai_review=False), runtime=runtime)
    seed_db(o.settings.db_path)
    await o.open()
    await install_positions(o)
    project = await o.projects.create("minions", path=str(repo), access=ProjectAccess.WORKTREE)
    await o.projects.configure(project.id, profile={"test": "python -c pass"})
    o.self_improve.clock = clock
    yield o
    for step in runtime.steps:
        step.release.set()
    await until(lambda: not o.scheduler.busy())
    await o.close()


async def until(condition: Callable[[], bool], timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise TimeoutError("condition not reached")
        await asyncio.sleep(0.01)


async def running_ticket(office: Office, runtime: StepRuntime, script: StepScript) -> int:
    """A ticket whose run is in progress inside `script`."""
    position = await office.org.find_position("writer")
    actor = await office.org.hire(position.id, "Lan")
    ticket = await office.tickets.create("Viết tài liệu cài đặt", assignee_actor_id=actor.id)
    runtime.scripts.append(script)
    runtime.steps.append(script)
    await office.scheduler.tick()
    await asyncio.wait_for(script.started.wait(), 10)
    return ticket.id


async def merge_to_office_code(office: Office) -> str:
    """Another ticket merged a change to src/minions of the office's project (AO-74); returns its key."""
    project = await office.self_improve.project()
    repo = Path(project.path)
    merged = await office.tickets.create("Sửa ngưỡng tín hiệu tự cải tiến", project_id=project.id)
    (repo / "src/minions/app.py").write_text("VERSION = 2\n", encoding="utf-8")
    git(repo, "commit", "-qam", "v2")
    await office.self_improve.after_merge(merged, project, git(repo, "rev-parse", "HEAD"))
    return merged.key


async def stopped_at_next_call(office: Office, script: StepScript) -> None:
    """The restart is due, then the run reaches its next tool call and ends its turn."""
    await office.self_improve.tick()
    script.release.set()
    await until(lambda: not office.scheduler.busy())


async def resumed_session(office: Office, runtime: FakeRuntime) -> str | None:
    """The office started again on the new code: the ticket's next run and the session it resumes."""
    office.scheduler.hold = None
    await office.scheduler.tick()
    await until(lambda: len(runtime.specs) >= 2)
    return runtime.specs[1].resume_session_id


async def comment_bodies(office: Office, ticket_id: int) -> list[str]:
    return [c.body for c in await office.tickets.comments(ticket_id)]


# ---- AC-1: the run in progress stops at its next tool call --------------------------------------------------------


async def test_ac1_the_next_tool_call_of_a_run_in_progress_is_not_run(office, runtime) -> None:
    script = StepScript()
    await running_ticket(office, runtime, script)
    await merge_to_office_code(office)

    await stopped_at_next_call(office, script)

    assert script.next_call == GateDecision.DENY


async def test_ac1_the_stopped_run_leaves_its_ticket_todo_with_a_wake(office, runtime) -> None:
    script = StepScript()
    ticket_id = await running_ticket(office, runtime, script)
    await merge_to_office_code(office)

    await stopped_at_next_call(office, script)

    ticket = await office.tickets.get(ticket_id)
    wakes = [w.ticket_id for w in await office.wakes.pending()]
    assert (ticket.status, YIELD_NOTE in await comment_bodies(office, ticket_id), wakes) == (TicketStatus.TODO, True, [ticket_id])


async def test_ac1_the_office_exits_once_the_stopped_run_is_over(office, runtime) -> None:
    script = StepScript()
    await running_ticket(office, runtime, script)
    await merge_to_office_code(office)
    await stopped_at_next_call(office, script)

    await office.self_improve.tick()

    assert (office.exit_requested.is_set(), office.exit_code) == (True, RESTART_EXIT)


async def test_ac1_the_office_stays_up_while_the_run_has_not_reached_a_tool_call(office, runtime) -> None:
    await running_ticket(office, runtime, StepScript())
    await merge_to_office_code(office)

    await office.self_improve.tick()

    assert office.exit_requested.is_set() is False


async def test_cd1_a_run_stopped_between_two_tool_calls_resumes_the_same_session(office, runtime) -> None:
    script = StepScript()
    await running_ticket(office, runtime, script)
    await merge_to_office_code(office)
    await stopped_at_next_call(office, script)

    session = await resumed_session(office, runtime)

    assert session == "sess-before-restart"


# ---- AC-2: past the limit a run still in a tool is cut --------------------------------------------------------------


async def test_ac2_a_long_command_past_the_limit_is_cut_with_the_recovery_note(office, runtime, clock) -> None:
    ticket_id = await running_ticket(office, runtime, StepScript(open_tool=("Bash", {"command": "uv run pytest -q"})))
    await merge_to_office_code(office)
    await office.self_improve.tick()
    clock.now += LIMIT_S

    await office.self_improve.tick()

    reasons = (await office.wakes.pending())[0].payload["reasons"]
    assert (office.exit_code, (await comment_bodies(office, ticket_id))[-1], reasons[-1].get("recovery")) == (RESTART_EXIT, CUT_NOTE, True)


async def test_ac2_a_long_command_just_before_the_limit_is_not_cut(office, runtime, clock) -> None:
    await running_ticket(office, runtime, StepScript(open_tool=("Bash", {"command": "uv run pytest -q"})))
    await merge_to_office_code(office)
    await office.self_improve.tick()
    clock.now += LIMIT_S - 1

    await office.self_improve.tick()

    assert office.exit_requested.is_set() is False


# ---- CD-1: a check, a git command that writes, or a merge ends before the restart, even past the limit ---------------


@pytest.mark.parametrize(
    "open_tool",
    [("mcp__office__stage_complete", {"summary": "Xong bước build"}), ("Bash", {"command": "git commit -m 'Stop runs at the next tool call'"}),
     ("Bash", {"command": "git merge main"}), ("PowerShell", {"command": "git rebase main"})],
)
async def test_cd1_a_step_that_must_finish_is_not_cut_past_the_limit(office, runtime, clock, open_tool) -> None:
    await running_ticket(office, runtime, StepScript(open_tool=open_tool))
    await merge_to_office_code(office)
    await office.self_improve.tick()
    clock.now += LIMIT_S + 60

    await office.self_improve.tick()

    assert office.exit_requested.is_set() is False


async def test_cd1_a_merge_in_progress_past_the_limit_keeps_the_office_up(office, runtime, clock, monkeypatch) -> None:
    await running_ticket(office, runtime, StepScript())
    await merge_to_office_code(office)
    await office.self_improve.tick()
    monkeypatch.setattr(office.merges, "merging", lambda: True)
    clock.now += LIMIT_S + 60

    await office.self_improve.tick()

    assert office.exit_requested.is_set() is False


async def test_cd1_a_run_stopped_after_its_check_past_the_limit_resumes_the_same_session(office, runtime, clock) -> None:
    script = StepScript(open_tool=("mcp__office__stage_complete", {"summary": "Xong bước build"}))
    await running_ticket(office, runtime, script)
    await merge_to_office_code(office)
    await office.self_improve.tick()
    clock.now += LIMIT_S + 60
    await stopped_at_next_call(office, script)

    session = await resumed_session(office, runtime)

    assert session == "sess-before-restart"


# ---- AC-3: the page's band ---------------------------------------------------------------------------------------


async def test_ac3_the_band_names_the_merged_ticket_and_the_runs_still_going(office, runtime) -> None:
    await running_ticket(office, runtime, StepScript())
    key = await merge_to_office_code(office)

    await office.self_improve.tick()

    assert office.self_improve.hold_view() == {"ticket": key, "since": START, "runs": 1}


async def test_ac3_no_merge_waiting_shows_no_band(office) -> None:
    await office.self_improve.tick()

    assert office.self_improve.hold_view() is None
