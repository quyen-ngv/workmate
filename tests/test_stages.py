"""Team copilot: one AI engineer, people (anyone may approve), a ticket going through stages with human gates."""

from __future__ import annotations

import copy
import json
import shutil
import subprocess
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from minions.app import Office
from minions.config import Settings
from minions.domain.ids import new_id
from minions.domain.run import TurnResult, TurnStatus, Usage
from minions.domain.work import InteractionKind, InteractionStatus, Project, ProjectAccess, Ticket, TicketStatus
from minions.runtimes.base import GateDecision
from minions.tools.proposal_tools import propose_tickets

from .fakes import FakeRuntime, TurnCtx
from .seed import person, seed_db

S = TicketStatus

REQUIREMENTS = """\
# Hoàn tiền
## Acceptance criteria
- AC-1: Given đơn đã thanh toán trong 30 ngày, When khách yêu cầu hoàn tiền, Then hệ thống tạo lệnh hoàn.
- AC-2: Given đơn quá 30 ngày, When khách yêu cầu, Then hệ thống từ chối với lý do.
"""

PLAN_GOOD = """\
## Phương án A: thêm RefundPolicy
Ưu: tách luật. Nhược: thêm class.
## Phương án B: sửa trực tiếp RefundService
Ưu: nhanh. Nhược: khó test.
Khuyến nghị: A.
## Test plan
| AC | Test |
| AC-1 | test_ac1_refund_within_30_days |
| AC-2 | test_ac2_refund_rejected_after_30_days |
| TC | AC | Loại | Nội dung |
| TC-1 | AC-1 | hợp lệ | đơn 10 ngày được hoàn |
| TC-2 | AC-1 | biên | đơn đúng 30 ngày được hoàn |
| TC-3 | AC-2 | hợp lệ | đơn 40 ngày bị từ chối |
| TC-4 | AC-2 | biên | đơn 31 ngày bị từ chối |
"""
PLAN_NO_EDGE_FOR_AC2 = PLAN_GOOD.replace("| TC-4 | AC-2 | biên | đơn 31 ngày bị từ chối |\n", "")


def done(ctx: TurnCtx, text: str = "") -> TurnResult:
    return TurnResult(status=TurnStatus.COMPLETED, session_id=f"s-{ctx.spec.run_id}", text=text, usage=Usage(input_tokens=100, output_tokens=20))


@pytest.fixture
def runtime() -> FakeRuntime:
    return FakeRuntime(scripts=[])


@pytest.fixture
async def office(tmp_path, runtime) -> AsyncIterator[Office]:
    o = Office(Settings(data_dir=tmp_path / "home", approval_wait_s=0.05), runtime=runtime)
    seed_db(o.settings.db_path)
    await o.open()
    await o.start_notifier()
    yield o
    await o.close()


@pytest.fixture
async def people(office: Office):
    team = await office.teams.create_team("Billing", jira_project_key="bil")
    return team, person("Lan"), person("Minh"), person("Hoa")  # nobody is registered: a person is a name


async def pending(office: Office, kind: InteractionKind, ticket_id: int):
    return [i for i in await office.interactions.pending(ticket_id=ticket_id) if i.kind == kind]


async def test_code_ticket_goes_through_stages_with_gates_anyone_passes(office: Office, runtime: FakeRuntime, people) -> None:
    team, lan, minh, hoa = people
    ticket = await office.tickets.create("Hoàn tiền trong 30 ngày", description="Khách muốn hoàn tiền.")

    # understand #1: the AI asks the BA a multiple-choice question, then ends its turn
    async def ask(ctx: TurnCtx) -> TurnResult:
        assert "Current stage: understand" in ctx.spec.system_prompt
        out = await ctx.office("ask_human", {"question": "Đơn VIP có giới hạn 30 ngày không?", "options": ["Có", "Không"], "recommended": "Có"})
        assert "sent to the team" in out
        return done(ctx)

    # understand #2: requirements + dossier, then finish the stage → BA gate
    async def write_requirements(ctx: TurnCtx) -> TurnResult:
        assert "Lan: Có" in ctx.spec.prompt  # the answer, with who answered
        await ctx.office("doc_put", {"key": "requirements", "body": REQUIREMENTS, "base_revision": None})
        out = await ctx.office("stage_complete", {"summary": "AC xong"})
        assert "dossier" in out  # the dossier is a required output: the check fails first
        await ctx.office("dossier_update", {"section": "context", "body": "Khách cần hoàn tiền", "sources": ["msg:1"]})
        out = await ctx.office("stage_complete", {"summary": "Requirement có 2 AC"})
        assert "gate" in out
        return done(ctx)

    runtime.scripts += [ask, write_requirements]
    await office.stages.start(ticket.key, template="code", by="user", team_id=team.id, owner_user_id=lan.id)
    await office.scheduler.wait_idle(timeout=20)

    t = await office.tickets.get(ticket.id)
    assert t.status == S.IN_REVIEW and t.stage == "understand"
    status = await office.stages.status(t, viewer=lan.id)
    assert status["status"] == "needs_you" and status["who"] == ["mọi người"] and status["needs_viewer"]
    assert (await office.stages.status(t, viewer=minh.id))["needs_viewer"], "anyone may answer"

    question = (await pending(office, InteractionKind.QUESTION, ticket.id))[0]
    await office.answer(question.id, {"answer": "Có"}, by=lan.id)
    await office.scheduler.wait_idle(timeout=20)

    gate = (await pending(office, InteractionKind.APPROVE_STAGE, ticket.id))[0]
    assert gate.payload["stage"] == "understand" and "approver_names" not in gate.payload and "roles" not in gate.payload
    assert {c["id"] for c in gate.payload["checks"]} == {"outputs", "ac_testable", "sources_read"}  # SI-39

    # plan: a fresh session; the first plan has no options → checks fail; then a good plan → Dev gate
    async def plan(ctx: TurnCtx) -> TurnResult:
        assert ctx.spec.resume_session_id is None
        assert "Current stage: plan" in ctx.spec.system_prompt and "Khách cần hoàn tiền" in ctx.spec.prompt  # AO-35: the dossier is in the first turn
        await ctx.office("doc_put", {"key": "plan", "body": "Sửa RefundService.", "base_revision": None})
        out = await ctx.office("stage_complete", {"summary": "plan"})
        assert "plan_has_options" in out and "plan_has_ac_map" in out
        await ctx.office("doc_put", {"key": "plan", "body": PLAN_NO_EDGE_FOR_AC2, "base_revision": 1})
        out = await ctx.office("stage_complete", {"summary": "thiếu ca biên"})
        assert "test_design" in out and "AC-2 chỉ có ca hợp lệ" in out  # AC-15: the message names the AC
        await ctx.office("doc_put", {"key": "plan", "body": PLAN_GOOD, "base_revision": 2})
        out = await ctx.office("stage_complete", {"summary": "2 phương án, khuyến nghị A"})
        assert "gate" in out
        return done(ctx)

    runtime.scripts.append(plan)
    await office.answer(gate.id, {"approved": True}, by=lan.id)  # Lan asked for the ticket and approves it herself
    await office.scheduler.wait_idle(timeout=20)
    assert (await office.tickets.get_document(ticket.id, "requirements")).approved_revision == 1
    passed = await office.interactions.get(gate.id)
    assert passed.resolved_by == "Lan" and passed.response["by_name"] == "Lan" and passed.response["at"]

    # the Dev sends the plan back: same stage, attempt 2, the note reaches the AI
    async def replan(ctx: TurnCtx) -> TurnResult:
        assert "Reviewer's note: Dùng phương án B" in ctx.spec.prompt
        assert "attempt 2" in ctx.spec.prompt  # in the first message since AO-77
        await ctx.office("stage_complete", {"summary": "Theo phương án B\nCD-1: đã chọn phương án B"})  # AO-18
        return done(ctx)

    runtime.scripts.append(replan)
    plan_gate = (await pending(office, InteractionKind.APPROVE_STAGE, ticket.id))[0]
    await office.answer(plan_gate.id, {"approved": False, "note": "Dùng phương án B"}, by=minh.id)
    await office.scheduler.wait_idle(timeout=20)

    # build: steps are required, then handoff; no git workspace → tests_changed / repo checks are skipped
    async def build(ctx: TurnCtx) -> TurnResult:
        assert "Current stage: build" in ctx.spec.system_prompt
        out = await ctx.office("stage_complete", {"summary": "xong"})
        assert "steps_done" in out and "handoff" in out
        await ctx.office("plan_steps", {"steps": ["Viết test AC-1", "Code", "Chạy test"]})
        for i in (1, 2, 3):
            await ctx.office("step_done", {"index": i})
        await ctx.office("doc_put", {"key": "handoff", "body": "Chạy pytest", "base_revision": None})
        out = await ctx.office("stage_complete", {"summary": "Đã code và test\nCD-1: code theo phương án B"})
        assert "Next stage: pr" in out
        return done(ctx)

    async def open_pr(ctx: TurnCtx) -> TurnResult:
        out = await ctx.office("stage_complete", {"summary": "PR"})
        assert "pr_linked" in out
        await ctx.office("pr_link", {"url": "https://bitbucket.org/acme/billing/pull-requests/7"})
        out = await ctx.office("stage_complete", {"summary": "PR #7"})
        assert "external gate 'merge'" in out
        return done(ctx)

    runtime.scripts += [build, open_pr]
    plan_gate = (await pending(office, InteractionKind.APPROVE_STAGE, ticket.id))[0]
    await office.answer(plan_gate.id, {"approved": True}, by=minh.id)
    await office.scheduler.wait_idle(timeout=20)

    t = await office.tickets.get(ticket.id)
    assert t.stage == "pr" and t.pr_url and t.status == S.IN_REVIEW
    assert (await office.stages.status(t))["status"] == "waiting_external"

    async def close(ctx: TurnCtx) -> TurnResult:
        out = await ctx.office("stage_complete", {"summary": "Đã ghi kiến thức"})
        assert "kb_noted" in out  # knowledge must be written down (or explicitly "none")
        await ctx.office("kb_note", {"kind": "fact", "title": "Hạn hoàn tiền", "content": "Đơn thường 30 ngày, VIP 60 ngày", "sources": ["Lan, Q&A AO"]})
        await ctx.office("kb_note", {"kind": "decision", "title": "Tách RefundPolicy", "content": "Chọn phương án B theo Minh"})
        out = await ctx.office("stage_complete", {"summary": "Đã ghi 2 mục kiến thức"})
        assert "gate 'knowledge'" in out
        return done(ctx)

    runtime.scripts.append(close)
    await office.stages.external_passed(ticket.id, "merge", by=minh.id, note="PR #7 merged")
    await office.scheduler.wait_idle(timeout=20)

    knowledge_gate = (await pending(office, InteractionKind.APPROVE_STAGE, ticket.id))[0]
    assert knowledge_gate.payload["gate"] == "knowledge" and len(knowledge_gate.payload["kb"]) == 2
    await office.answer(knowledge_gate.id, {"approved": False, "note": "bỏ 2"}, by=lan.id)  # keep #1, drop #2
    statuses = [(i.title, i.status) for i in await office.knowledge.list(ticket_id=ticket.id)]
    assert sorted(statuses) == [("Hạn hoàn tiền", "verified"), ("Tách RefundPolicy", "rejected")]

    t = await office.tickets.get(ticket.id)
    assert t.status == S.DONE and t.stage == "close"
    runs = await office.stages.runs(ticket.id)
    assert [(r.stage, r.attempt, r.outcome) for r in runs] == [
        ("understand", 1, "completed"),
        ("plan", 1, "rejected"),
        ("plan", 2, "completed"),
        ("build", 1, "completed"),
        ("pr", 1, "completed"),
        ("close", 1, "completed"),
    ]
    assert runs[0].usage["input_tokens"] == 200  # two runs in the understand stage
    assert len({spec.resume_session_id for spec in runtime.specs if spec.resume_session_id}) <= 1


async def test_ask_human_takes_the_label_of_an_option_as_recommended(office: Office, runtime: FakeRuntime, people) -> None:
    team, lan, *_ = people
    ticket = await office.tickets.create("Báo cáo", description="x")

    async def ask(ctx: TurnCtx) -> TurnResult:
        from minions.tools.registry import ToolError

        options = ["A. Trả ngay", "B. Đợi"]
        with pytest.raises(ToolError) as err:  # no option has label C: the error lists the options to copy
            await ctx.office("ask_human", {"question": "Khi nào?", "options": options, "recommended": "C"})
        assert "copied exactly" in str(err.value) and '"A. Trả ngay"' in str(err.value) and '"B. Đợi"' in str(err.value)
        await ctx.office("ask_human", {"question": "Khi nào?", "options": options, "recommended": "a"})
        return done(ctx)

    runtime.scripts.append(ask)
    await office.stages.start(ticket.key, template="research", by="user", team_id=team.id, owner_user_id=lan.id)
    await office.scheduler.wait_idle(timeout=20)
    [question] = await pending(office, InteractionKind.QUESTION, ticket.id)
    assert question.payload["recommended"] == "A. Trả ngay"


async def test_ai_cannot_mark_a_staged_ticket_done(office: Office, runtime: FakeRuntime, people) -> None:
    team, lan, *_ = people
    ticket = await office.tickets.create("Báo cáo", description="x")

    async def cheat(ctx: TurnCtx) -> TurnResult:
        from minions.tools.registry import ToolError

        with pytest.raises(ToolError):
            await ctx.office("ticket_set_status", {"status": "done", "comment": "xong"})
        await ctx.office("ticket_set_status", {"status": "todo", "comment": "làm tiếp"})
        return done(ctx)

    runtime.scripts.append(cheat)
    await office.stages.start(ticket.key, template="research", by="user", team_id=team.id, owner_user_id=lan.id)
    await office.scheduler.wait_idle(timeout=20)
    assert (await office.tickets.get(ticket.id)).status != S.DONE


async def test_steer_interrupts_a_running_stage_and_pause_holds_wakes(office: Office, runtime: FakeRuntime, people) -> None:
    team, lan, minh, _ = people
    ticket = await office.tickets.create("Export CSV", description="x")
    seen: list[str] = []

    async def work(ctx: TurnCtx) -> TurnResult:
        await office.stages.steer(ticket.id, "Dùng dấu ; thay vì ,", by=minh.id)
        decision = await ctx.gate.before_tool("Read", {"file_path": "a.txt"}, None)
        seen.append(decision.decision.value)
        assert decision.decision == GateDecision.DENY
        return done(ctx)

    runtime.scripts.append(work)
    await office.stages.start(ticket.key, template="code", by="user", team_id=team.id, owner_user_id=lan.id)
    await office.scheduler.wait_idle(timeout=20)
    assert seen == ["deny"]

    await office.stages.pause(ticket.id, by=lan.id)
    await office.wakes.enqueue((await office.ensure_ai()).id, __import__("minions.domain.run", fromlist=["WakeSource"]).WakeSource.MANUAL, ticket_id=ticket.id)
    before = len(runtime.specs)
    await office.scheduler.tick()
    assert len(runtime.specs) == before  # paused: nothing starts
    assert (await office.stages.status(ticket.id))["status"] == "paused"
    await office.stages.resume(ticket.id, by=lan.id)
    await office.scheduler.wait_idle(timeout=20)
    assert len(runtime.specs) > before


async def test_activity_lines_have_a_sequence(office: Office, runtime: FakeRuntime, people) -> None:
    team, lan, *_ = people
    ticket = await office.tickets.create("Đọc code", description="x")

    async def work(ctx: TurnCtx) -> TurnResult:
        await ctx.sink("text", {"text": "Đọc RefundService để hiểu luật hiện tại."})
        await ctx.sink("tool_use", {"tool": "Read", "input": {"file_path": "src/main/java/a/b/RefundService.java"}, "id": "t1"})
        await ctx.sink("tool_result", {"id": "t1", "error": False, "text": "..."})
        await ctx.sink("tool_use", {"tool": "Bash", "input": {"command": "mvn -q test"}, "id": "t2"})
        await ctx.sink("tool_result", {"id": "t2", "error": True, "text": "Tests run: 3, Failures: 1"})
        await ctx.sink("tool_use", {"tool": "Edit", "input": {"file_path": "x/Refund.java", "old_string": "a", "new_string": "b\nc"}, "id": "t3"})
        return done(ctx)

    runtime.scripts.append(work)
    await office.stages.start(ticket.key, template="code", by="user", team_id=team.id, owner_user_id=lan.id)
    await office.scheduler.wait_idle(timeout=20)
    run = (await office.runs.for_ticket(ticket.id))[0]
    acts = await office.runs.activities(run.id)
    seqs = [a["seq"] for a in acts]
    assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs)
    kinds = [(a["kind"], a["status"]) for a in acts]
    assert ("narration", "ok") in kinds and ("read", "running") in kinds and ("read", "ok") in kinds
    assert ("command", "error") in kinds
    edit = next(a for a in acts if a["kind"] == "edit")
    assert edit["fields"]["added"] == 2 and edit["fields"]["removed"] == 1
    assert "a/b/RefundService.java" in next(a for a in acts if a["kind"] == "read")["title"]


async def test_anyone_answers_a_question(office: Office, people) -> None:
    _team, _lan, minh, _hoa = people
    ticket = await office.tickets.create("X", description="x")
    item = await office.interactions.create(InteractionKind.QUESTION, {"question": "?"}, ticket_id=ticket.id)
    resolved = await office.answer(item.id, {"answer": "a"}, by=minh.id)
    assert resolved.status == InteractionStatus.ANSWERED and resolved.response["answered_by"] == "Minh" and resolved.resolved_by == "Minh"


# ---- SI-31: one ticket at a time per project ------------------------------------------------------------


IDENTITY = ["-c", "user.name=t", "-c", "user.email=t@x", "-c", "commit.gpgsign=false"]


def git(path: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(path), *IDENTITY, *args], check=True, capture_output=True, text=True).stdout.strip()


async def code_project(office: Office, tmp_path: Path, name: str = "Leave") -> Project:
    """A code project on a git worktree (an empty folder becomes a repo with one commit on main) that runs one ticket
    at a time: off by default since AO-47, chosen here because these tests are about the queue."""
    project = await office.projects.create(name, path=str(tmp_path / name.lower()), access=ProjectAccess.WORKTREE)
    return await office.projects.set_one_at_a_time(project.id, True)


async def begin(office: Office, project: Project, title: str) -> Ticket:
    ticket = await office.tickets.create(title, description="x", project_id=project.id)
    return await office.stages.start(ticket.id, template="code", by="user")


async def drop_wakes(office: Office, *tickets: Ticket) -> None:
    for ticket in tickets:
        await office.db.execute("DELETE FROM wake_requests WHERE ticket_id = ?", (ticket.id,))


async def close(office: Office, ticket: Ticket, to: TicketStatus) -> None:
    if to == S.DONE:
        ai = await office.ensure_ai()
        run_id = new_id("run")
        await office.tickets.checkout(ticket.id, ai.id, run_id)
        await office.tickets.transition(ticket.id, S.DONE, by="Minions", run_id=run_id)
    else:
        await office.tickets.transition(ticket.id, to, by="user")


async def assert_waits(office: Office, ticket: Ticket, front: Ticket) -> None:
    """`ticket` waits for `front` in the project's queue: blocked, no run starts for it, its wake is kept."""
    current = await office.tickets.get(ticket.id)
    assert current.status == S.BLOCKED
    assert await office.tickets.open_blockers(ticket.id) == [front.key]
    assert await office.tickets.queue_blockers(ticket.id) == [front.key]
    assert await office.scheduler.tick() == []
    assert await office.wakes.pending_for((await office.ensure_ai()).id, ticket.id) is not None


@pytest.mark.parametrize("path", ["stages.start", "backlog", "proposal"])
async def test_ac1_second_ticket_waits(office: Office, tmp_path: Path, path: str) -> None:
    from .test_propose_tickets import cards, ctx_for

    project = await code_project(office, tmp_path)
    a = await begin(office, project, "SI-a")
    await drop_wakes(office, a)  # SI-a's own run is not what this test looks at
    if path == "stages.start":
        b = await begin(office, project, "SI-b")
    elif path == "backlog":
        b = await office.tickets.create("SI-b", description="x", project_id=project.id, status=S.BACKLOG)
        b = await office.proposals.start_backlog(b.key, by="user")
    else:
        dm = await office.chat.dm((await office.ensure_ai()).id)
        item = {"title": "SI-b", "why": "w", "description": "d", "workflow": "code", "project": project.name}
        await propose_tickets({"items": [item]}, await ctx_for(office, conversation=dm.id))
        [card] = await cards(office)
        await office.answer(card.id, {"approved": True}, by="user")
        b = await office.tickets.get((await office.interactions.get(card.id)).response["created"][0])
    assert b.stage == "understand"
    await assert_waits(office, b, a)
    comments = [c.body for c in await office.tickets.comments(b.id)]
    assert any(f"Chờ {a.key} xong" in body for body in comments)


async def test_ac2_status_waiting_label_beats_pending_wake(office: Office, tmp_path: Path) -> None:
    project = await code_project(office, tmp_path)
    a = await begin(office, project, "SI-a")
    b = await begin(office, project, "SI-b")
    assert await office.wakes.pending_for((await office.ensure_ai()).id, b.id) is not None
    status = await office.stages.status(b.id)
    # AO-15: waiting in line is its own status (grey), not "blocked" (red)
    assert (status["status"], status["status_label"], status["waiting_for"]) == ("in_line", "#1 trong hàng", a.key)
    plain = await office.stages.status(a.id)
    assert plain["status"] == "queued" and plain["waiting_for"] is None


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
async def test_ac3_done_releases_and_worktree_from_latest_main(office: Office, runtime: FakeRuntime, tmp_path: Path) -> None:
    project = await code_project(office, tmp_path)
    repo = Path(project.path or "")
    a = await begin(office, project, "SI-a")
    await drop_wakes(office, a)
    b = await begin(office, project, "SI-b")
    (repo / "a.py").write_text("a = 1\n", encoding="utf-8")
    git(repo, "add", "a.py")
    git(repo, "commit", "-q", "-m", "SI-a merged")
    tip = git(repo, "rev-parse", "main")

    await close(office, a, S.DONE)

    assert (await office.tickets.get(b.id)).status == S.TODO
    assert await office.tickets.open_blockers(b.id) == []
    wake = await office.wakes.pending_for((await office.ensure_ai()).id, b.id)
    assert wake is not None and "blockers_resolved" in [r["source"] for r in wake.payload["reasons"]]
    heads: list[str] = []

    async def first_turn(ctx: TurnCtx) -> TurnResult:
        heads.append(git(ctx.spec.cwd, "rev-parse", "HEAD"))
        return done(ctx)

    runtime.scripts.append(first_turn)
    assert len(await office.scheduler.tick()) == 1
    await office.scheduler.wait_idle(timeout=20)
    assert heads[0] == tip


async def test_ac4_cancel_releases(office: Office, tmp_path: Path) -> None:
    project = await code_project(office, tmp_path)
    a = await begin(office, project, "SI-a")
    b = await begin(office, project, "SI-b")
    await close(office, a, S.CANCELLED)
    assert (await office.tickets.get(b.id)).status == S.TODO
    assert await office.wakes.pending_for((await office.ensure_ai()).id, b.id) is not None
    assert (await office.stages.status(b.id))["waiting_for"] is None


async def test_ac5_cancel_middle_moves_up(office: Office, tmp_path: Path) -> None:
    project = await code_project(office, tmp_path)
    a = await begin(office, project, "SI-a")
    await drop_wakes(office, a)
    b = await begin(office, project, "SI-b")
    c = await begin(office, project, "SI-c")
    assert await office.tickets.queue_blockers(c.id) == [b.key]

    await close(office, b, S.CANCELLED)

    await assert_waits(office, c, a)
    assert (await office.stages.status(c.id))["status_label"] == "#1 trong hàng"
    await close(office, a, S.DONE)
    assert (await office.tickets.get(c.id)).status == S.TODO
    assert await office.tickets.open_blockers(c.id) == []


async def test_ac6_option_off_runs_as_before(office: Office, tmp_path: Path) -> None:
    project = await code_project(office, tmp_path)
    await office.projects.set_one_at_a_time(project.id, False)
    await begin(office, project, "SI-a")
    b = await begin(office, project, "SI-b")
    assert b.status == S.TODO
    assert await office.tickets.open_blockers(b.id) == [] and await office.tickets.queue_blockers(b.id) == []
    assert await office.wakes.pending_for((await office.ensure_ai()).id, b.id) is not None


async def test_ac7_subtickets_and_plain_tickets_not_queued(office: Office, tmp_path: Path) -> None:
    project = await code_project(office, tmp_path)
    ai = await office.ensure_ai()
    a = await begin(office, project, "SI-a")
    a1 = await office.tickets.create("SI-a1", description="x", parent_id=a.id, assignee_actor_id=ai.id)
    t = await office.tickets.create("SI-t", description="x", project_id=project.id, assignee_actor_id=ai.id)
    for ticket in (a1, t):
        current = await office.tickets.get(ticket.id)
        assert current.status == S.TODO and await office.tickets.open_blockers(ticket.id) == []
        assert await office.wakes.pending_for(ai.id, ticket.id) is not None

    await close(office, a, S.DONE)
    b = await begin(office, project, "SI-b")
    assert b.status == S.TODO and await office.tickets.open_blockers(b.id) == []


async def test_ac8_turn_off_releases_queue_only(office: Office, tmp_path: Path) -> None:
    project = await code_project(office, tmp_path)
    ai = await office.ensure_ai()
    a = await begin(office, project, "SI-a")
    d = await office.tickets.create("SI-d", description="x")  # a real dependency, in another project
    b = await office.tickets.create("SI-b", description="x", project_id=project.id, blocked_by=[d.id])
    b = await office.stages.start(b.id, template="code", by="user")
    e = await begin(office, project, "SI-e")
    assert sorted(await office.tickets.open_blockers(b.id)) == sorted([a.key, d.key])
    await drop_wakes(office, e)

    project = await office.projects.set_one_at_a_time(project.id, False)
    released = await office.tickets.release_queue(project.id)

    assert released == 1 and not project.runs_one_at_a_time
    assert (await office.tickets.get(b.id)).status == S.BLOCKED
    assert await office.tickets.open_blockers(b.id) == [d.key] and await office.tickets.queue_blockers(b.id) == []
    assert (await office.stages.status(b.id))["waiting_for"] is None
    assert (await office.tickets.get(e.id)).status == S.TODO and await office.tickets.open_blockers(e.id) == []
    assert await office.wakes.pending_for(ai.id, e.id) is not None


async def test_ac8_turn_off_does_not_wake_released_tickets_again(office: Office, tmp_path: Path) -> None:
    project = await code_project(office, tmp_path)
    ai = await office.ensure_ai()
    a = await begin(office, project, "SI-a")
    b = await begin(office, project, "SI-b")
    await close(office, a, S.DONE)  # SI-b runs now; its queue edge to the closed SI-a stays
    await drop_wakes(office, b)

    await office.projects.set_one_at_a_time(project.id, False)

    assert await office.tickets.release_queue(project.id) == 0
    assert await office.wakes.pending_for(ai.id, b.id) is None


async def test_ac9_ticket_just_started_counts_as_latest(office: Office, tmp_path: Path) -> None:
    """Review F2: a ticket whose first stage run is not written yet is the newest of the project, never the oldest."""
    project = await code_project(office, tmp_path)
    await begin(office, project, "SI-y")
    x = await office.tickets.create("SI-x", description="x", project_id=project.id)
    await office.db.execute("UPDATE tickets SET stage = 'understand', stage_template = 'code' WHERE id = ?", (x.id,))
    z = await begin(office, project, "SI-z")
    assert await office.tickets.queue_blockers(z.id) == [x.key]


async def test_ac9_turn_on_keeps_running_then_queues_after_latest(office: Office, tmp_path: Path) -> None:
    project = await code_project(office, tmp_path)
    await office.projects.set_one_at_a_time(project.id, False)
    a = await begin(office, project, "SI-a")
    b = await begin(office, project, "SI-b")

    project = await office.projects.set_one_at_a_time(project.id, True)

    assert project.runs_one_at_a_time
    for ticket in (a, b):
        assert (await office.tickets.get(ticket.id)).status == S.TODO and await office.tickets.open_blockers(ticket.id) == []
    c = await begin(office, project, "SI-c")
    assert await office.tickets.queue_blockers(c.id) == [b.key]


async def test_ac10_defaults_by_kind_and_access(office: Office, tmp_path: Path) -> None:
    # AO-47 AC-6: a project that never chose runs its tickets side by side, whatever its kind and access
    cases = [("code", ProjectAccess.WORKTREE, False), ("code", ProjectAccess.DIRECT, False), ("code", ProjectAccess.READ_ONLY, False), ("reference", ProjectAccess.WORKTREE, False)]
    for kind, access, expected in cases:
        stored = Project(id=f"old-{kind}-{access.value}", name=f"{kind}-{access.value}", kind=kind, access=access).model_dump(exclude={"one_at_a_time", "runs_one_at_a_time"})
        assert "one_at_a_time" not in stored  # a project saved before SI-31
        await office.db.execute(
            "INSERT INTO projects(id, name, config_json, created_at) VALUES (?, ?, ?, ?)", (stored["id"], stored["name"], json.dumps(stored), "2026-11-01T00:00:00Z")
        )
        assert (await office.projects.get(stored["id"])).runs_one_at_a_time is expected
        folder = tmp_path / f"new-{kind}-{access.value}"
        folder.mkdir()
        created = await office.projects.create(f"new-{kind}-{access.value}", path=str(folder), access=access)
        created = await office.projects.configure(created.id, kind=kind)
        assert created.runs_one_at_a_time is expected
        assert created.model_dump()["runs_one_at_a_time"] is expected


async def test_ac10_migration_adds_blocker_kind(office: Office) -> None:
    columns = {r["name"]: r for r in await office.db.fetchall("PRAGMA table_info(ticket_blockers)")}
    assert columns["kind"]["dflt_value"] == "'dep'" and columns["kind"]["notnull"] == 1
    a = await office.tickets.create("A", description="x")
    b = await office.tickets.create("B", description="x", blocked_by=[a.id])
    row = await office.db.fetchone("SELECT kind FROM ticket_blockers WHERE ticket_id = ?", (b.id,))
    assert row["kind"] == "dep" and await office.tickets.queue_blockers(b.id) == []


# ---- AO-15: the queue in order, grey when in line, a ticket moved to the front -----------------------------------


async def chain(office: Office, project: Project, n: int) -> list[Ticket]:
    """H ← A ← B ← … (n tickets): H holds the project and runs (checked out), the others wait in line."""
    head = await begin(office, project, "H")
    await drop_wakes(office, head)
    await office.tickets.checkout(head.id, (await office.ensure_ai()).id, new_id("run"))
    return [head] + [await begin(office, project, t) for t in "ABCDEFG"[: n - 1]]


async def line(office: Office) -> dict[str, int]:
    """Key → #N of every ticket in line."""
    where = await office.tickets.queue_positions()
    return {(await office.tickets.get(ticket_id)).key: n for ticket_id, (_head, n) in where.items()}


async def test_ao15_status_table_in_line_is_not_blocked(office: Office, tmp_path: Path) -> None:
    """AC-2 (TC-5..7): only queue edges → in_line "#N trong hàng"; a real dependency or a person's block → blocked."""
    project = await code_project(office, tmp_path)
    h, a, b = await chain(office, project, 3)
    st = await office.stages.status(b.id)
    assert (st["status"], st["status_label"], st["waiting_for"], st["queue_position"]) == ("in_line", "#2 trong hàng", a.key, 2)
    assert (await office.stages.status(h.id))["queue_position"] is None

    other = await office.tickets.create("dep", description="x")
    await office.tickets.add_blocker(b.id, other.id)  # a real dependency: red whatever the queue says
    st = await office.stages.status(b.id)
    assert (st["status"], st["queue_position"]) == ("blocked", 2) and other.key in st["status_label"]

    k = await office.tickets.create("K", description="x")
    await office.stages.start(k.id, template="code", by="user")
    await drop_wakes(office, k)
    await office.db.execute("UPDATE tickets SET status = 'blocked' WHERE id = ?", (k.id,))  # a person blocked it
    assert (await office.stages.status(k.id))["status"] == "blocked"


async def test_ao15_front_rewires_chain_keeps_head_running(office: Office, tmp_path: Path) -> None:
    """AC-3 (TC-10): C (#3) to the front: H ← C ← A ← B; H keeps running, nobody leaves the line."""
    project = await code_project(office, tmp_path)
    h, a, b, c = await chain(office, project, 4)
    assert await line(office) == {a.key: 1, b.key: 2, c.key: 3}
    run_id = (await office.tickets.get(h.id)).checkout_run_id

    await office.stages.front(c.key, "", by="user")

    assert await line(office) == {c.key: 1, a.key: 2, b.key: 3}
    head = await office.tickets.get(h.id)
    assert (head.status, head.checkout_run_id) == (S.IN_PROGRESS, run_id)
    for t in (a, b, c):
        assert (await office.tickets.get(t.id)).status == S.BLOCKED
    assert await office.tickets.queue_blockers(c.id) == [h.key] and await office.tickets.queue_blockers(a.id) == [c.key]


async def test_ao15_front_then_head_closes_releases_only_front(office: Office, tmp_path: Path) -> None:
    """AC-3 (TC-11): when H closes, C runs next; A and B still wait."""
    project = await code_project(office, tmp_path)
    h, a, b, c = await chain(office, project, 4)
    await drop_wakes(office, a, b, c)
    await office.stages.front(c.key, "gấp", by="user")
    await office.tickets.transition(h.id, S.DONE, by="Minions", run_id=(await office.tickets.get(h.id)).checkout_run_id)

    assert (await office.tickets.get(c.id)).status == S.TODO
    wake = await office.wakes.pending_for((await office.ensure_ai()).id, c.id)
    assert wake is not None and "blockers_resolved" in [r["source"] for r in wake.payload["reasons"]]
    assert [(await office.tickets.get(t.id)).status for t in (a, b)] == [S.BLOCKED, S.BLOCKED]
    assert await line(office) == {a.key: 1, b.key: 2}


@pytest.mark.parametrize(("moved", "expected"), [("B", "BAC"), ("A", None), ("C", "CAB")])
async def test_ao15_front_from_any_place(office: Office, tmp_path: Path, moved: str, expected: str | None) -> None:
    """AC-3 (TC-12/13): #2 swaps with #1; from the middle the one behind it moves up; #1 is refused (AC-7)."""
    from minions.domain.errors import Conflict

    project = await code_project(office, tmp_path)
    _h, *rest = await chain(office, project, 4)
    keys = dict(zip("ABC", [t.key for t in rest], strict=True))
    if expected is None:
        with pytest.raises(Conflict, match="đầu hàng"):
            await office.stages.front(keys[moved], "", by="user")
        expected = "ABC"
    else:
        await office.stages.front(keys[moved], "", by="user")
    assert await line(office) == {keys[x]: n for n, x in enumerate(expected, start=1)}


async def test_ao15_front_keeps_real_dependency(office: Office, tmp_path: Path) -> None:
    """AC-3 (TC-14): a real dependency stays; the ticket is #1 but still blocked (red)."""
    project = await code_project(office, tmp_path)
    _h, _a, b = await chain(office, project, 3)
    other = await office.tickets.create("dep", description="x")
    await office.tickets.add_blocker(b.id, other.id)
    await office.stages.front(b.key, "", by="user")
    assert (await line(office))[b.key] == 1
    assert other.key in await office.tickets.open_blockers(b.id)
    assert (await office.stages.status(b.id))["status"] == "blocked"


@pytest.mark.parametrize("reason", ["sửa lỗi treo tool", ""])
async def test_ao15_front_comment_and_audit(office: Office, tmp_path: Path, reason: str) -> None:
    """AC-6 (TC-19/20): a comment (who, #k → #1, reason when given) and one `queue:front` audit row."""
    project = await code_project(office, tmp_path)
    _h, _a, _b, c = await chain(office, project, 4)
    await office.stages.front(c.key, reason, by="user")
    name = await office.teams.name_of("user")
    last = (await office.tickets.comments(c.id))[-1].body
    assert name in last and "#3 → #1" in last and (reason in last if reason else last.endswith("#1"))
    rows = await office.db.fetchall("SELECT ticket_id, target, detail_json FROM audit_log WHERE action = 'queue:front'")
    assert len(rows) == 1 and rows[0]["ticket_id"] == c.id and rows[0]["target"] == c.key
    detail = json.loads(rows[0]["detail_json"])
    assert (detail["by"], detail["by_name"], detail["from"], detail["reason"]) == ("user", name, 3, reason)


async def test_ao15_front_refused_changes_nothing(office: Office, tmp_path: Path) -> None:
    """AC-7 (TC-21..23): not in line, closed, unknown: refused; no edge, comment or audit."""
    from minions.domain.errors import Conflict, NotFound

    project = await code_project(office, tmp_path)
    h, a, b = await chain(office, project, 3)
    k = await office.tickets.create("K", description="x")
    before = (await line(office), len(await office.tickets.comments(h.id)), len(await office.tickets.comments(k.id)))
    for ticket in (h, k):
        with pytest.raises(Conflict, match="không xếp hàng"):
            await office.stages.front(ticket.key, "", by="user")
    await office.tickets.transition(b.id, S.CANCELLED, by="user")
    with pytest.raises(Conflict):
        await office.stages.front(b.key, "", by="user")
    with pytest.raises(NotFound):
        await office.stages.front("AO-999", "", by="user")
    assert (await line(office), len(await office.tickets.comments(h.id)), len(await office.tickets.comments(k.id))) == (
        {a.key: 1}, before[1], before[2])  # fmt: skip
    assert await office.db.fetchall("SELECT id FROM audit_log WHERE action = 'queue:front'") == []


async def test_ao15_cli_stage_front(office: Office, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """AC-4 (TC-15/16): `minions stage <key> front [lý do]` does what the API does and prints #1; a ticket not in line fails."""
    import argparse

    from minions.cli_team import cmd_stage
    from minions.domain.errors import Conflict

    project = await code_project(office, tmp_path)
    h, a, b, c = await chain(office, project, 4)
    await cmd_stage(office, argparse.Namespace(key=c.key, action="front", text=["gấp"]))
    assert f"đã đưa {c.key} lên #1 (trước: #3)" in capsys.readouterr().out
    assert await line(office) == {c.key: 1, a.key: 2, b.key: 3}
    with pytest.raises(Conflict):
        await cmd_stage(office, argparse.Namespace(key=h.key, action="front", text=[]))
    assert await line(office) == {c.key: 1, a.key: 2, b.key: 3}


# ---- AO-18: binding directives CD-n ----------------------------------------------------------------------------------

BLOCK = "# Binding directives"
TRUTH = "The approved requirements (rev {}) are the source of truth"


async def test_ac1_ac2_gate_notes_reach_plan_and_build(office: Office, runtime: FakeRuntime, people) -> None:
    team, lan, _, _ = people
    owner = person("Owner")
    ticket = await office.tickets.create("Miễn check", description="owner/lead/dev được miễn check.")
    seen = []

    async def understand(ctx: TurnCtx) -> TurnResult:
        seen.append(copy.copy(ctx.spec))  # the spec is reused for the reminder turn
        await ctx.office("doc_put", {"key": "requirements", "body": REQUIREMENTS, "base_revision": None})
        await ctx.office("dossier_update", {"section": "context", "body": "Miễn check", "sources": ["msg:1"]})
        assert "gate" in await ctx.office("stage_complete", {"summary": "2 AC"})
        return done(ctx)

    async def plan(ctx: TurnCtx) -> TurnResult:
        seen.append(copy.copy(ctx.spec))  # the spec is reused for the reminder turn
        await ctx.office("doc_put", {"key": "plan", "body": PLAN_GOOD, "base_revision": None})
        out = await ctx.office("stage_complete", {"summary": "2 phương án"})
        assert "gate_notes_addressed" in out and "CD-1 (Owner, duyệt cổng requirement)" in out  # AC-10, TC-21
        out = await ctx.office("stage_complete", {"summary": "2 phương án\nCD-1: không có việc cần làm — chỉ chọn phương án"})
        assert "gate" in out  # AC-11
        return done(ctx)

    async def build(ctx: TurnCtx) -> TurnResult:
        seen.append(copy.copy(ctx.spec))  # the spec is reused for the reminder turn
        out = await ctx.office("stage_complete", {"summary": "CD-1: đã thêm form inline"})
        assert "gate_notes_addressed" in out and "CD-2 (Lan, duyệt cổng plan)" in out and "CD-1 (" not in out  # TC-20
        return done(ctx)

    runtime.scripts += [understand, plan, build]
    await office.stages.start(ticket.key, template="code", by="user", team_id=team.id)
    await office.scheduler.wait_idle(timeout=20)
    gate = (await pending(office, InteractionKind.APPROVE_STAGE, ticket.id))[0]
    await office.answer(gate.id, {"approved": True, "note": "không dùng prompt()"}, by=owner.id)
    await office.scheduler.wait_idle(timeout=20)
    gate = (await pending(office, InteractionKind.APPROVE_STAGE, ticket.id))[0]
    await office.answer(gate.id, {"approved": True, "note": "giữ API cũ"}, by=lan.id)
    await office.scheduler.wait_idle(timeout=20)

    understand_spec, plan_spec, build_spec = seen
    assert BLOCK not in understand_spec.system_prompt  # TC-2
    assert TRUTH.format(1) not in understand_spec.prompt  # AC-9: nothing approved yet
    cd1 = '- CD-1 · Owner · duyệt cổng requirement: "không dùng prompt()"'
    cd2 = '- CD-2 · Lan · duyệt cổng plan: "giữ API cũ"'
    # directives are in every message since AO-77, no longer in the system prompt
    assert plan_spec.resume_session_id is None and cd1 in plan_spec.prompt and "CD-2" not in plan_spec.prompt  # AC-1
    assert build_spec.resume_session_id is None and cd1 in build_spec.prompt and cd2 in build_spec.prompt  # AC-2
    lines = build_spec.prompt.splitlines()
    at = lines.index("Ticket description:")
    assert lines[at - 1].startswith(TRUTH.format(1)) and lines[at + 1] == "owner/lead/dev được miễn check."  # AC-8


async def test_ac6_blank_gate_note_is_no_directive(office: Office, people) -> None:
    ticket = await office.tickets.create("Ghi chú trống", description="x")
    card = await office.interactions.create(InteractionKind.APPROVE_STAGE, {"stage": "understand", "gate": "requirement"}, ticket_id=ticket.id)
    await office.interactions.resolve(card.id, {"approved": True, "note": "   ", "by_name": "Owner"}, by="Owner")  # TC-11

    found = await office.stages.directives(ticket)

    assert found == []


async def test_ac3_rejection_note_is_a_directive(office: Office, people) -> None:
    ticket = await office.tickets.create("Trả lại", description="x")
    rejected = await office.interactions.create(InteractionKind.APPROVE_STAGE, {"stage": "plan", "gate": "plan"}, ticket_id=ticket.id)
    await office.interactions.resolve(rejected.id, {"approved": False, "note": "thiếu AC lỗi", "by_name": "Lan"}, by="Lan")
    approved = await office.interactions.create(InteractionKind.APPROVE_STAGE, {"stage": "plan", "gate": "plan"}, ticket_id=ticket.id)
    await office.interactions.resolve(approved.id, {"approved": True, "note": "", "by_name": "Lan"}, by="Lan")

    found = await office.stages.directives(ticket)

    assert [(d.code, d.source, d.text) for d in found] == [("CD-1", "trả lại cổng plan", "thiếu AC lỗi")]  # TC-13


async def test_ac3_ac4_pr_prompt_lists_rejection_and_steer(office: Office, runtime: FakeRuntime, people) -> None:
    team, lan, _, _ = people
    owner = person("Owner")
    office.settings.auto_pr = False  # the AI runs stage pr, so its prompt can be read
    ticket = await office.tickets.create("Ép trạng thái", description="x")
    await office.stages.start(ticket.key, template="code", by="user", team_id=team.id)
    await office.scheduler.wait_idle(timeout=20)
    for stage, gate, response, by in (
        ("understand", "requirement", {"approved": True, "note": ""}, owner.id),
        ("plan", "plan", {"approved": False, "note": "thiếu AC lỗi"}, lan.id),
        ("plan", "plan", {"approved": True, "note": ""}, lan.id),
    ):
        card = await office.interactions.create(InteractionKind.APPROVE_STAGE, {"stage": stage, "gate": gate, "docs": []}, ticket_id=ticket.id)
        await office.answer(card.id, response, by=by)
        await office.scheduler.wait_idle(timeout=20)
    await office.stages.steer(ticket.id, "dừng run khi ép status", by=owner.id)  # at stage build
    await office.tickets.add_comment(ticket.id, "🧭 Chỉ dẫn từ Hoa: không phải steer", author_kind="actor", author_id="Minions")  # TC-8
    await office.scheduler.wait_idle(timeout=20)
    # TC-17: a newer requirements revision that nobody approved does not move the line
    await office.tickets.put_document(ticket.id, "requirements", REQUIREMENTS, author="Minions", base_revision=None)
    await office.tickets.put_document(ticket.id, "requirements", REQUIREMENTS + "\n", author="Minions", base_revision=1)
    await office.db.execute("UPDATE documents SET approved_revision = 1 WHERE ticket_id = ? AND key = 'requirements'", (ticket.id,))

    seen = []

    async def pr(ctx: TurnCtx) -> TurnResult:
        seen.append(copy.copy(ctx.spec))  # the spec is reused for the reminder turn
        return done(ctx)

    runtime.scripts.append(pr)
    await office.stages.advance(ticket.id, by="user")
    await office.scheduler.wait_idle(timeout=20)
    turn = seen[0].prompt  # directives are in every message since AO-77
    assert '- CD-1 · Lan · trả lại cổng plan: "thiếu AC lỗi"' in turn  # AC-3
    assert '- CD-2 · Owner · steer ở bước build: "dừng run khi ép status"' in turn and "CD-3" not in turn  # AC-4, TC-8
    assert "CD-n: <how you handled it>" not in turn  # pr does not answer them
    assert TRUTH.format(1) in seen[0].prompt


async def test_ac4_steer_keeps_the_stage_it_was_given_in(office: Office, people) -> None:
    team, _, _, _ = people
    ticket = await office.tickets.create("Steer", description="x")
    await office.stages.start(ticket.key, template="code", by="user", team_id=team.id)
    await office.scheduler.wait_idle(timeout=20)
    await office.stages.steer(ticket.id, "giữ API cũ", by=person("Owner").id)
    card = await office.interactions.create(InteractionKind.APPROVE_STAGE, {"stage": "understand", "gate": "requirement", "docs": []}, ticket_id=ticket.id)
    await office.answer(card.id, {"approved": True, "note": ""}, by="Lan")
    await office.scheduler.wait_idle(timeout=20)
    # the steer looks as if given after the plan run started (timestamps are per second)
    await office.db.execute("UPDATE comments SET created_at = '2999-01-01T00:00:00+00:00' WHERE ticket_id = ? AND author_kind = 'steer'", (ticket.id,))

    found = await office.stages.directives(ticket)

    assert [(d.code, d.source, d.text) for d in found] == [("CD-1", "steer ở bước understand", "giữ API cũ")]


async def test_ac4_older_steer_takes_the_stage_running_then(office: Office, people) -> None:
    team, _, _, _ = people
    ticket = await office.tickets.create("Steer", description="x")
    await office.stages.start(ticket.key, template="code", by="user", team_id=team.id)
    await office.scheduler.wait_idle(timeout=20)
    card = await office.interactions.create(InteractionKind.APPROVE_STAGE, {"stage": "understand", "gate": "requirement", "docs": []}, ticket_id=ticket.id)
    await office.answer(card.id, {"approved": True, "note": ""}, by="Lan")
    await office.scheduler.wait_idle(timeout=20)
    # a steer written before AO-18 has no audit line
    await office.tickets.add_comment(ticket.id, "🧭 Chỉ dẫn từ Owner: giữ API cũ", author_kind="steer", author_id="Owner")

    found = await office.stages.directives(ticket)

    assert [(d.code, d.source, d.text) for d in found] == [("CD-1", "steer ở bước plan", "giữ API cũ")]


async def test_ac7_remarks_on_items_are_not_directives(office: Office, people) -> None:
    ticket = await office.tickets.create("Remark", description="x")
    for response in ({"approved": True, "note": "", "comments": [{"item": "AC-2", "text": "sửa AC-2"}]}, {"approved": True, "note": "a", "comments": [{"item": "AC-1", "text": "r"}]}):
        card = await office.interactions.create(InteractionKind.APPROVE_STAGE, {"stage": "understand", "gate": "requirement"}, ticket_id=ticket.id)
        await office.interactions.resolve(card.id, {**response, "by_name": "Lan"}, by="Lan")
    assert [(d.code, d.text) for d in await office.stages.directives(ticket)] == [("CD-1", "a")]  # TC-14, TC-15


@pytest.mark.parametrize(
    ("gate", "by"),
    [("knowledge", "Lan"), ("plan", "self-improve")],
)
async def test_ac7_knowledge_gate_or_self_improve_note_is_no_directive(office: Office, people, gate: str, by: str) -> None:
    ticket = await office.tickets.create("Ghi chú không ràng buộc", description="x")
    card = await office.interactions.create(InteractionKind.APPROVE_STAGE, {"stage": "close", "gate": gate}, ticket_id=ticket.id)
    await office.interactions.resolve(card.id, {"approved": False, "note": "bỏ 2", "by_name": by}, by=by)

    found = await office.stages.directives(ticket)

    assert found == []


async def test_ac13_check_passes_without_directives(office: Office, people) -> None:
    ticket = await office.stages.start((await office.tickets.create("Không CD", description="x")).key, template="code", by="user")
    await office.scheduler.wait_idle(timeout=20)
    ticket = await office.tickets.get(ticket.id)
    stage = await office.stages.stage_def(ticket)
    srun = await office.stages.ensure_run(ticket)
    [result] = await office.stages.checks.run(ticket, stage, srun, workspace=None, run_id=None, only=["gate_notes_addressed"], summary="bất kỳ")
    assert result.status == "passed"  # TC-28


def test_ac14_check_in_plan_and_build_only() -> None:
    from minions.domain.stage import default_templates

    has = {(name, s.id) for name, t in default_templates().items() for s in t.stages if "gate_notes_addressed" in s.checks}
    assert has == {("code", "plan"), ("code", "build"), ("quick", "scope"), ("quick", "build")}  # TC-30, TC-31
