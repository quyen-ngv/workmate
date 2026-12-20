"""AO-42: the AI reads the full log of a check the office ran (runs/<run_id>/check-*.txt) of its own ticket's runs with
Read/Grep; logs of other tickets' runs, other files of a run folder and writes stay denied."""

from __future__ import annotations

import os
import sys
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from minions.app import Office
from minions.config import Settings
from minions.domain.org import Position, PositionPolicy
from minions.domain.run import TurnResult, TurnStatus
from minions.domain.work import ProjectAccess
from minions.runtimes.base import GateDecision
from minions.security.policy import Decision, PolicyEngine, ToolCallContext

from .fakes import FakeRuntime, TurnCtx
from .seed import copy_repo, seed_db

LOG = "check-repo-test.txt"


@pytest.fixture
def ws(tmp_path: Path) -> Path:
    path = tmp_path / "ws"
    path.mkdir()
    return path.resolve()


@pytest.fixture
def runs(tmp_path: Path) -> Path:
    """runs/run_a (a run of this ticket) and runs/run_b (a run of another ticket), each with its repo:test log."""
    root = tmp_path / "runs"
    for run_id in ("run_a", "run_b"):
        (root / run_id / "cmd").mkdir(parents=True)
        (root / run_id / LOG).write_text("FAILED tests/test_app.py::test_total\n", encoding="utf-8")
    return root.resolve()


@pytest.fixture
def engine(tmp_path: Path) -> PolicyEngine:
    return PolicyEngine(protected_dirs=[tmp_path / "appdata"])


def ctx(ws: Path, check_log_dirs: list[Path]) -> ToolCallContext:
    position = Position(id="p", name="dev", title="Dev", policy=PositionPolicy())
    return ToolCallContext(position=position, workspace=ws, check_log_dirs=check_log_dirs)


# ---- policy -----------------------------------------------------------------------------------------------------


def test_ac1_read_check_log_of_own_run_is_allowed(engine, ws, runs):
    verdict = engine.decide("Read", {"file_path": str(runs / "run_a" / LOG)}, ctx(ws, [runs / "run_a"]))

    assert verdict.decision == Decision.ALLOW


def test_ac1_read_file_with_other_suffix_next_to_log_is_denied(engine, ws, runs):
    (runs / "run_a" / "check-repo-test.log").write_text("x", encoding="utf-8")

    verdict = engine.decide("Read", {"file_path": str(runs / "run_a" / "check-repo-test.log")}, ctx(ws, [runs / "run_a"]))

    assert verdict.decision == Decision.DENY


def test_ac2_grep_check_log_of_own_run_is_allowed(engine, ws, runs):
    verdict = engine.decide("Grep", {"pattern": "FAILED", "path": str(runs / "run_a" / LOG)}, ctx(ws, [runs / "run_a"]))

    assert verdict.decision == Decision.ALLOW


def test_ac2_grep_whole_run_folder_is_denied(engine, ws, runs):
    verdict = engine.decide("Grep", {"pattern": "FAILED", "path": str(runs / "run_a")}, ctx(ws, [runs / "run_a"]))

    assert verdict.decision == Decision.DENY


@pytest.mark.parametrize("tool, key", [("Read", "file_path"), ("Grep", "path")])
def test_ac3_log_of_run_of_other_ticket_is_denied(engine, ws, runs, tool, key):
    verdict = engine.decide(tool, {"pattern": "FAILED", key: str(runs / "run_b" / LOG)}, ctx(ws, [runs / "run_a"]))

    assert verdict.decision == Decision.DENY
    assert "outside this ticket's workspace" in verdict.reason


@pytest.mark.parametrize("tool", ["Write", "Edit"])
def test_ac4_changing_check_log_of_own_run_is_denied(engine, ws, runs, tool):
    args = {"file_path": str(runs / "run_a" / LOG), "content": "PASSED", "old_string": "FAILED", "new_string": "PASSED"}

    verdict = engine.decide(tool, args, ctx(ws, [runs / "run_a"]))

    assert verdict.decision == Decision.DENY


def test_ac5_file_in_subfolder_of_own_run_is_denied(engine, ws, runs):
    (runs / "run_a" / "cmd" / "x.txt").write_text("x", encoding="utf-8")

    verdict = engine.decide("Read", {"file_path": str(runs / "run_a" / "cmd" / "x.txt")}, ctx(ws, [runs / "run_a"]))

    assert verdict.decision == Decision.DENY


def test_ac5_file_not_named_check_in_own_run_is_denied(engine, ws, runs):
    (runs / "run_a" / "review-clean.txt").write_text("x", encoding="utf-8")

    verdict = engine.decide("Read", {"file_path": str(runs / "run_a" / "review-clean.txt")}, ctx(ws, [runs / "run_a"]))

    assert verdict.decision == Decision.DENY


def test_ac6_path_going_up_to_run_of_other_ticket_is_denied(engine, ws, runs):
    raw = str(runs / "run_a" / ".." / "run_b" / LOG)

    verdict = engine.decide("Read", {"file_path": raw}, ctx(ws, [runs / "run_a"]))

    assert verdict.decision == Decision.DENY


def test_ac6_symlink_in_own_run_to_log_of_other_ticket_is_denied(engine, ws, runs):
    link = runs / "run_a" / "check-link.txt"
    try:
        os.symlink(runs / "run_b" / LOG, link)
    except OSError:
        pytest.skip("this system does not let the test create a symlink")

    verdict = engine.decide("Read", {"file_path": str(link)}, ctx(ws, [runs / "run_a"]))

    assert verdict.decision == Decision.DENY


@pytest.mark.parametrize("tool, key", [("Read", "file_path"), ("Grep", "path")])
def test_ac7_run_without_ticket_cannot_read_check_log(engine, ws, runs, tool, key):
    verdict = engine.decide(tool, {"pattern": "FAILED", key: str(runs / "run_a" / LOG)}, ctx(ws, []))

    assert verdict.decision == Decision.DENY


# ---- a ticket's run, through the executor and the gate ---------------------------------------------------------------


@pytest.fixture
def runtime() -> FakeRuntime:
    return FakeRuntime(scripts=[])


@pytest.fixture
async def office(tmp_path: Path, runtime: FakeRuntime) -> AsyncIterator[Office]:
    o = Office(Settings(data_dir=tmp_path / "home", approval_wait_s=0.05, check_round_limit=0), runtime=runtime)
    seed_db(o.settings.db_path)
    await o.open()
    await o.start_notifier()
    yield o
    await o.close()


async def past_run(office: Office, ticket_id: int, run_id: str) -> Path:
    """A finished run of the ticket whose repo:test check left its log; returns the log's path."""
    await office.db.execute(
        "INSERT INTO runs(id, actor_id, kind, ticket_id, status, started_at, finished_at) VALUES (?, ?, 'ticket', ?, 'succeeded', ?, ?)",
        (run_id, (await office.ensure_ai()).id, ticket_id, "2026-12-19T17:00:00Z", "2026-12-19T17:13:00Z"),
    )
    folder = office.settings.runs_dir / run_id
    folder.mkdir(parents=True)
    (folder / LOG).write_text("FAILED tests/test_app.py::test_total\n", encoding="utf-8")
    return folder / LOG


async def reads(office: Office, runtime: FakeRuntime, ticket_id: int, paths: list[Path]) -> list[GateDecision]:
    """The AI's turn on the ticket reads each path; returns the gate's decisions."""
    decisions: list[GateDecision] = []

    async def turn(ctx: TurnCtx) -> TurnResult:
        for path in paths:
            decisions.append(await ctx.tool("Read", {"file_path": str(path)}))
        return TurnResult(status=TurnStatus.COMPLETED, session_id=f"s-{ctx.spec.run_id}")

    runtime.scripts.append(turn)
    await office.tickets.assign(ticket_id, (await office.ensure_ai()).id, by="user")
    await office.scheduler.wait_idle(timeout=20)
    return decisions


async def test_ac1_ticket_run_reads_log_of_its_earlier_run(office: Office, runtime: FakeRuntime):
    ticket = await office.tickets.create("Hoàn tiền", description="x")
    log = await past_run(office, ticket.id, "run_e50ac1b93f1a")

    decisions = await reads(office, runtime, ticket.id, [log])

    assert decisions == [GateDecision.ALLOW]


async def test_ac3_ticket_run_cannot_read_log_of_other_ticket_run(office: Office, runtime: FakeRuntime):
    ticket = await office.tickets.create("Hoàn tiền", description="x")
    other = await office.tickets.create("Đối soát", description="x")
    log = await past_run(office, other.id, "run_0b7c2d9e4f11")

    decisions = await reads(office, runtime, ticket.id, [log])

    assert decisions == [GateDecision.DENY]


# ---- the result of stage_complete ---------------------------------------------------------------------------------

HINT = "Read or Grep"


async def finish(office: Office, runtime: FakeRuntime, ticket_id: int) -> str:
    """The AI's turn calls stage_complete once; returns the tool's output."""
    outputs: list[str] = []

    async def turn(ctx: TurnCtx) -> TurnResult:
        outputs.append(await ctx.office("stage_complete", {"summary": "Tổng tiền"}))
        return TurnResult(status=TurnStatus.COMPLETED, session_id=f"s-{ctx.spec.run_id}")

    runtime.scripts.append(turn)
    await office.tickets.assign(ticket_id, (await office.ensure_ai()).id, by="user")
    await office.scheduler.wait_idle(timeout=30)
    return outputs[0]


async def test_ac8_failed_check_with_log_tells_how_to_read_it(office: Office, runtime: FakeRuntime, tmp_path: Path):
    repo = copy_repo(tmp_path / "svc", {"src/app.py": "def total(x):\n    return x\n"})
    project = await office.projects.create("svc", path=str(repo), access=ProjectAccess.WORKTREE)
    await office.projects.configure(project.id, profile={"test": [sys.executable, "-c", "import sys; sys.exit(1)"]})
    ticket = await office.tickets.create("Tổng tiền", description="x", project_id=project.id)
    await office.db.execute("UPDATE tickets SET stage = 'build', stage_template = 'code' WHERE id = ?", (ticket.id,))

    output = await finish(office, runtime, ticket.id)

    assert "- repo:test:" in output
    assert "log: " in output
    assert f"{HINT} the file on a `log:` line" in output


async def test_ac8_failed_check_without_log_has_no_hint(office: Office, runtime: FakeRuntime):
    ticket = await office.tickets.create("Hoàn tiền", description="x")
    team_id = await office.teams.default_team_id(create=True)
    await office.db.execute("UPDATE tickets SET stage = 'pr', stage_template = 'code', team_id = ? WHERE id = ?", (team_id, ticket.id))

    output = await finish(office, runtime, ticket.id)

    assert "- pr_linked:" in output
    assert HINT not in output
