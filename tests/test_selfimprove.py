"""The office improving its own code: what stops it, the digest of what went wrong, the self-improvement ticket, its
gates and merge driven without a person, the restart on new code and how the next start reads it, and the supervisor
that restarts the office and rolls back a version that does not come up."""

from __future__ import annotations

import argparse
import json
import socket
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace

import pytest

from mimions.app import Office
from mimions.config import Settings
from mimions.domain.ids import utcnow
from mimions.domain.work import InteractionKind, ProjectAccess, Ticket, TicketStatus, branch_name
from mimions.services import selfimprove
from mimions.services.selfimprove import MARKER, RESTART_EXIT, RESULT, SUPERVISED_ENV
from mimions.supervise import Supervisor
from mimions.tools.registry import ToolCtx
from mimions.tools.self_tools import run_events, self_improve_skip

from .fakes import FakeRuntime
from .seed import build_repo, git, seed_db


@pytest.fixture
async def office(tmp_path, monkeypatch) -> AsyncIterator[Office]:
    repo = build_repo(tmp_path / "code", {"app.py": "print('v1')\n"})
    monkeypatch.setattr(selfimprove, "code_root", lambda: repo)
    o = Office(Settings(data_dir=tmp_path / "home", self_improve={"enabled": True}), runtime=FakeRuntime(scripts=[]))
    seed_db(o.settings.db_path)
    await o.open()
    project = await o.projects.create("mimions", path=str(repo), access=ProjectAccess.WORKTREE)
    await o.projects.configure(project.id, profile={"test": "python -c pass"})
    yield o
    await o.close()


async def add_run(office: Office, *, status: str = "failed", error: str | None = None, ticket_id: int | None = None) -> str:
    actor = await office.ensure_ai()
    run_id = f"run_{abs(hash((status, error, ticket_id, utcnow()))) % 10**9}"
    await office.db.execute(
        "INSERT INTO runs(id, actor_id, kind, ticket_id, status, error, started_at, finished_at) VALUES (?, ?, 'ticket', ?, ?, ?, ?, ?)",
        (run_id, actor.id, ticket_id, status, error, utcnow(), utcnow()),
    )
    return run_id


async def add_stage_run(office: Office, ticket: Ticket, stage: str, *, cost: float, minutes: int, purpose: str | None = None) -> str:
    """A finished run of `ticket` that worked in `stage`, ended 2026-12-20 10:00 UTC."""
    actor = await office.ensure_ai()
    stage_run = await office.db.execute(
        "INSERT INTO stage_runs(ticket_id, stage, attempt, started_at) VALUES (?, ?, 1, '2026-12-20T09:00:00+00:00')", (ticket.id, stage)
    )
    run_id = f"run_stage_{stage_run.lastrowid}"
    await office.db.execute(
        "INSERT INTO runs(id, actor_id, kind, ticket_id, status, started_at, finished_at, cost_usd, stage_run_id, purpose) "
        "VALUES (?, ?, 'ticket', ?, 'succeeded', datetime('2026-12-20 10:00:00', ?), '2026-12-20 10:00:00', ?, ?, ?)",
        (run_id, actor.id, ticket.id, f"-{minutes} minutes", cost, stage_run.lastrowid, purpose),
    )
    return run_id


async def add_event(office: Office, run_id: str, kind: str, payload: dict) -> None:
    await office.db.execute("INSERT INTO run_events(run_id, kind, payload_json, created_at) VALUES (?, ?, ?, ?)",
                            (run_id, kind, json.dumps(payload), utcnow()))


# ---- what stops it ---------------------------------------------------------------------------------------------


async def test_it_says_why_it_cannot_run(office: Office) -> None:
    assert await office.self_improve.problems() == []
    repo = Path((await office.self_improve.project()).path)
    (repo / "app.py").write_text("print('dirty')\n", encoding="utf-8")
    assert "chưa commit" in " ".join(await office.self_improve.problems())
    git(repo, "checkout", "--", "app.py")
    git(repo, "checkout", "-b", "feature")
    assert "đang chạy ở nhánh «feature»" in " ".join(await office.self_improve.problems())
    git(repo, "checkout", "-q", "main")
    project = await office.self_improve.project()
    await office.projects.configure(project.id, profile={"build": "python -c pass"})
    assert "chưa có lệnh test" in " ".join(await office.self_improve.problems())
    office.settings.self_improve.enabled = False
    assert "đang tắt" in (await office.self_improve.problems())[0]


# ---- the review ---------------------------------------------------------------------------------------------


async def test_the_digest_groups_what_went_wrong(office: Office) -> None:
    bad = await add_run(office, error="process ended while the run was active")
    await add_event(office, bad, "tool_use", {"id": "t1", "tool": "Bash", "input": {"command": "kiro-cli --version"}})
    await add_event(office, bad, "tool_result", {"id": "t1", "error": True, "text": "which: no kiro-cli in PATH"})
    await add_event(office, bad, "health", {"state": "looping", "title": "sửa test_waive.py 3 lần mà không chạy lại test"})
    await add_event(office, bad, "check", {"id": "tests_changed", "status": "failed", "summary": "không có test nào đổi"})
    await add_run(office, status="succeeded")
    text, signals, _light = await office.self_improve.digest("2000-01-01")
    assert signals == 4
    assert "## Run lỗi" in text and "process ended" in text
    assert "- Bash ×1" in text and "no kiro-cli" in text
    assert "[looping]" in text and "tests_changed" in text


async def test_ac1_a_build_run_of_a_ticket_now_at_pr_is_named_with_build(office: Office) -> None:
    ticket = await office.tickets.create("Runtime chạy agent qua CLI")
    run = await add_stage_run(office, ticket, "build", cost=2.0, minutes=10)
    await add_event(office, run, "check", {"id": "review_clean", "status": "failed", "summary": "1 medium chưa trả lời"})
    await office.db.execute("UPDATE tickets SET stage = 'pr' WHERE id = ?", (ticket.id,))

    text, _signals, _light = await office.self_improve.digest("2000-01-01")

    assert f"- review_clean — {ticket.key}/build ({run}): 1 medium chưa trả lời" in text


async def test_ac1_a_run_without_a_stage_run_is_named_without_a_stage(office: Office) -> None:
    ticket = await office.tickets.create("Runtime chạy agent qua CLI")
    await office.db.execute("UPDATE tickets SET stage = 'pr' WHERE id = ?", (ticket.id,))
    run = await add_run(office, status="succeeded", ticket_id=ticket.id)
    await add_event(office, run, "check", {"id": "review_clean", "status": "failed", "summary": "1 medium chưa trả lời"})

    text, _signals, _light = await office.self_improve.digest("2000-01-01")

    assert f"- review_clean — {ticket.key} ({run}): 1 medium chưa trả lời" in text


async def seed_usual_runs(office: Office) -> None:
    """Five build runs near $6 / 20 minutes and ten pr runs at $0.50 / 2 minutes: the median of all runs is a pr run."""
    earlier = await office.tickets.create("Cảnh báo hạn mức 7 ngày")
    for cost in (5.5, 5.8, 6.0, 6.2, 6.5):
        await add_stage_run(office, earlier, "build", cost=cost, minutes=20)
    for _ in range(10):
        await add_stage_run(office, earlier, "pr", cost=0.5, minutes=2)


async def test_ac2_a_build_run_near_other_build_runs_is_not_heavy(office: Office) -> None:
    await seed_usual_runs(office)
    ticket = await office.tickets.create("Runtime chạy agent qua CLI")
    await add_stage_run(office, ticket, "build", cost=7.19, minutes=25)

    text, _signals, _light = await office.self_improve.corrections("2000-01-01")

    assert "Run tốn hoặc lâu bất thường" not in text


async def test_ac2_a_build_run_three_times_the_build_median_is_heavy_against_build(office: Office) -> None:
    await seed_usual_runs(office)
    ticket = await office.tickets.create("Runtime chạy agent qua CLI")
    run = await add_stage_run(office, ticket, "build", cost=19.0, minutes=25)

    text, _signals, _light = await office.self_improve.corrections("2000-01-01")

    assert f"- {ticket.key}/build ({run}): $19.00, 25 phút (thường ở build: $6.20, 20 phút)" in text


async def test_ac2_a_stage_with_fewer_than_five_runs_is_compared_with_all_stages(office: Office) -> None:
    await seed_usual_runs(office)
    ticket = await office.tickets.create("Runtime chạy agent qua CLI")
    run = await add_stage_run(office, ticket, "plan", cost=19.0, minutes=25)

    text, _signals, _light = await office.self_improve.corrections("2000-01-01")

    assert f"- {ticket.key}/plan ({run}): $19.00, 25 phút (thường: $0.50, 2 phút)" in text


async def test_ac3_cheap_reviewer_runs_do_not_pull_the_usual_down(office: Office) -> None:
    earlier = await office.tickets.create("Cảnh báo hạn mức 7 ngày")
    for _ in range(10):
        await add_stage_run(office, earlier, "build", cost=0.1, minutes=1, purpose="review")
    for cost in (5.5, 6.0, 6.5):
        await add_stage_run(office, earlier, "build", cost=cost, minutes=20)
    ticket = await office.tickets.create("Runtime chạy agent qua CLI")
    await add_stage_run(office, ticket, "build", cost=7.19, minutes=25)

    text, _signals, _light = await office.self_improve.corrections("2000-01-01")

    assert "Run tốn hoặc lâu bất thường" not in text


async def test_a_review_opens_one_ticket_within_the_limits(office: Office) -> None:
    run = await add_run(office, error="boom")
    ticket = await office.self_improve.review("thử")
    assert ticket is not None and ticket.stage == "understand"
    assert ticket.title == "Tự cải tiến: thử" and "boom" in ticket.description and run in ticket.description
    assert (await office.self_improve.rows("open"))[0]["ticket_id"] == ticket.id
    assert await office.self_improve.review("lần hai") is None, "max_open: one at a time"
    with pytest.raises(Exception, match="chưa xong"):
        await office.self_improve.review("tay", manual=True)
    # its own runs never start a review: a failure of the self-improvement ticket is not a signal
    await office.db.execute("UPDATE self_improve SET state = 'closed'")
    await add_run(office, error="lỗi của chính nó", ticket_id=ticket.id)
    text, signals, _light = await office.self_improve.digest("2000-01-01")
    assert signals == 1 and "boom" in text and "lỗi của chính nó" not in text


async def test_nothing_wrong_means_no_ticket_unless_asked(office: Office) -> None:
    assert await office.self_improve.review("lịch") is None
    assert (await office.self_improve.review("tay", manual=True)) is not None


# ---- driving its own ticket -----------------------------------------------------------------------------------


async def test_gates_are_passed_and_the_merge_started(office: Office, monkeypatch) -> None:
    await add_run(office, error="boom")
    ticket = await office.self_improve.review("thử")
    gate = SimpleNamespace(kind=InteractionKind.APPROVE_STAGE, id="i1")
    answered, merged = [], []
    monkeypatch.setattr(office.interactions, "pending", lambda **kw: _done([gate]))
    monkeypatch.setattr(office.stages, "answer_gate", lambda item, response, by: _done(answered.append((item.id, response["approved"], by))))
    monkeypatch.setattr(office.merges, "panel", lambda key: _done({"available": True, "ready": True}))
    monkeypatch.setattr(office.stages, "current_run", lambda t: _done(SimpleNamespace(id=7)))
    monkeypatch.setattr(office.merges, "start", lambda key, by: _done(merged.append((key, by))))
    await office.self_improve.tick()
    await office.self_improve.tick()
    assert answered[0] == ("i1", True, "self-improve")
    assert merged == [(ticket.key, "self-improve")], "one merge try per finished PR stage"


async def _done(value):
    return value


async def test_after_a_merge_it_restarts_only_under_the_supervisor(office: Office, monkeypatch) -> None:
    await add_run(office, error="boom")
    ticket = await office.self_improve.review("thử")
    repo = Path((await office.self_improve.project()).path)
    before = git(repo, "rev-parse", "HEAD")
    (repo / "app.py").write_text("print('v2')\n", encoding="utf-8")
    git(repo, "commit", "-am", "v2")
    after = git(repo, "rev-parse", "HEAD")
    await office.tickets.add_work_product(ticket.id, "merge", after[:7], {"sha": after})

    monkeypatch.delenv(SUPERVISED_ENV, raising=False)
    await office.self_improve.tick()
    row = (await office.self_improve.rows())[0]
    assert (row["state"], row["before_sha"], row["after_sha"]) == ("merged", before, after)
    assert not office.exit_requested.is_set() and office.scheduler.hold is None

    monkeypatch.setenv(SUPERVISED_ENV, "1")
    monkeypatch.setattr(type(office.scheduler), "running", property(lambda s: {"run_x": "busy"}))
    await office.self_improve.tick()
    assert office.scheduler.hold and not office.exit_requested.is_set(), "no new run; the one in progress finishes first"
    monkeypatch.setattr(type(office.scheduler), "running", property(lambda s: {}))
    await office.self_improve.tick()
    assert office.exit_requested.is_set() and office.exit_code == RESTART_EXIT
    marker = json.loads((office.settings.data_dir / MARKER).read_text(encoding="utf-8"))
    assert (marker["before"], marker["after"], marker["ticket_id"]) == (before, after, ticket.id)
    assert (await office.self_improve.rows())[0]["state"] == "restarting"


async def test_the_next_start_reads_how_the_restart_went(office: Office, monkeypatch) -> None:
    await add_run(office, error="boom")
    ticket = await office.self_improve.review("thử")
    data = office.settings.data_dir
    (data / MARKER).write_text(json.dumps({"ticket_id": ticket.id, "before": "a" * 40, "after": "b" * 40}), encoding="utf-8")
    await office.self_improve.after_start()
    assert (await office.self_improve.rows())[0]["state"] == "live" and not (data / MARKER).exists()

    reopened = []
    monkeypatch.setattr(office.stages, "reopen", lambda ref, target, reason, by: _done(reopened.append((target, by))))
    (data / MARKER).write_text(json.dumps({"ticket_id": ticket.id, "before": "a" * 40, "after": "b" * 40}), encoding="utf-8")
    (data / RESULT).write_text(json.dumps({"rolled_back": True, "reason": "ImportError: x"}), encoding="utf-8")
    await office.self_improve.after_start()
    assert reopened == [("build", "self-improve")]
    assert (await office.self_improve.rows())[0]["state"] == "open"
    assert not (data / RESULT).exists()


async def test_the_ai_reads_a_run_and_can_skip(office: Office) -> None:
    run = await add_run(office, error="boom")
    await add_event(office, run, "tool_result", {"id": "t", "error": True, "text": "Exit code 127"})
    ticket = await office.self_improve.review("thử")
    actor = await office.ensure_ai()
    ctx = ToolCtx(office, actor, None, "run_now", ticket_id=ticket.id)  # type: ignore[arg-type]
    text = await run_events({"run_id": run}, ctx)
    assert "Lỗi: boom" in text and "tool_result: LỖI Exit code 127" in text
    await self_improve_skip({"reason": "lỗi môi trường"}, ctx)
    assert (await office.tickets.get(ticket.id)).status == TicketStatus.CANCELLED
    assert (await office.self_improve.rows())[0]["state"] == "skipped"


async def test_ac1_skip_from_the_running_run_cancels_the_ticket_but_not_the_run(office: Office, monkeypatch) -> None:
    await add_run(office, error="boom")
    ticket = await office.self_improve.review("thử")
    running = await add_run(office, status="running", ticket_id=ticket.id)
    cancelled: list[str] = []
    monkeypatch.setattr(office.runtime, "cancel", lambda run_id: _done(cancelled.append(run_id)))
    ctx = ToolCtx(office, await office.ensure_ai(), None, running, ticket_id=ticket.id)  # type: ignore[arg-type]

    await self_improve_skip({"reason": "đã được AO-42 sửa"}, ctx)

    assert (await office.tickets.get(ticket.id)).status == TicketStatus.CANCELLED
    assert (await office.self_improve.rows())[0]["state"] == "skipped"
    assert cancelled == [], "the run calling the tool finishes its turn"


async def test_ac2_tick_with_two_signals_opens_no_ticket(office: Office) -> None:
    await add_run(office, error="boom")
    await add_run(office, error="hết thời gian chờ")

    await office.self_improve.tick()

    assert await office.self_improve.rows() == []


async def test_ac2_tick_with_only_light_signals_opens_no_ticket(office: Office) -> None:
    run = await add_run(office, status="succeeded")
    await add_event(office, run, "deviation", {"what": "đổi tên biến", "why": "rõ hơn", "major": False})
    await add_event(office, run, "deviation", {"what": "thêm một test", "why": "thiếu ca biên", "major": False})
    await add_event(office, run, "deviation", {"what": "tách hàm", "why": "dài quá 40 dòng", "major": False})

    await office.self_improve.tick()

    assert await office.self_improve.rows() == []


async def test_ac2_three_signals_with_one_not_light_open_a_ticket(office: Office) -> None:
    run = await add_run(office, error="process ended while the run was active")
    await add_event(office, run, "deviation", {"what": "đổi tên biến", "why": "rõ hơn", "major": False})
    await add_event(office, run, "deviation", {"what": "thêm một test", "why": "thiếu ca biên", "major": False})

    await office.self_improve.tick()

    assert len(await office.self_improve.rows()) == 1


async def test_ac2_signals_below_the_threshold_add_up_into_one_ticket(office: Office) -> None:
    await add_run(office, error="boom")
    await add_run(office, error="hết thời gian chờ")
    await office.self_improve.tick()
    await add_run(office, error="mất kết nối tới kiro-cli")

    await office.self_improve.tick()

    rows = await office.self_improve.rows()
    description = (await office.tickets.get(rows[0]["ticket_id"])).description
    assert len(rows) == 1
    assert "boom" in description and "hết thời gian chờ" in description and "mất kết nối tới kiro-cli" in description


# ---- the supervisor ---------------------------------------------------------------------------------------------

FAKE_OFFICE = r"""
import http.server, os, sys, threading
state = os.environ["FAKE_STATE"]
n = int(open(state).read()) if os.path.exists(state) else 0
open(state, "w").write(str(n + 1))
port = int(sys.argv[sys.argv.index("--port") + 1])
if n == 0:
    sys.exit(75)  # asks for a restart on new code
if n == 1:
    print("ImportError: the new code is broken")
    sys.exit(1)  # the new code does not start
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200); self.end_headers(); self.wfile.write(b"{}")
        threading.Thread(target=server.shutdown).start()
    def log_message(self, *a):
        pass
server = http.server.HTTPServer(("127.0.0.1", port), H)
server.serve_forever()
"""


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_the_supervisor_rolls_back_code_that_does_not_start(tmp_path) -> None:
    repo = build_repo(tmp_path / "code", {"app.py": "v1\n"})
    before = git(repo, "rev-parse", "HEAD")
    (repo / "app.py").write_text("v2\n", encoding="utf-8")
    git(repo, "commit", "-am", "v2")
    after = git(repo, "rev-parse", "HEAD")
    home = tmp_path / "home"
    home.mkdir()
    (home / MARKER).write_text(json.dumps({"ticket_id": 1, "repo": str(repo), "before": before, "after": after}), encoding="utf-8")
    script = tmp_path / "fake_office.py"
    script.write_text(FAKE_OFFICE, encoding="utf-8")
    port = free_port()
    sup = Supervisor(argparse.Namespace(home=str(home), host=None, port=port, no_browser=True), health_timeout_s=15, crash_delays_s=(0.1,))
    sup.base = [sys.executable, str(script), "--port", str(port)]
    sup.env["FAKE_STATE"] = str(tmp_path / "state")
    assert sup.run() == 0
    assert git(repo, "rev-parse", "HEAD") == before, "main is back on the commit before the merge"
    result = json.loads((home / RESULT).read_text(encoding="utf-8"))
    assert result["rolled_back"] and "ImportError" in result["reason"] and "đã quay về" in result["reason"]
    assert (tmp_path / "state").read_text() == "3"
    assert "ImportError" in (home / "logs" / "serve.log").read_text(encoding="utf-8")


async def test_the_first_review_reads_the_whole_history(office: Office) -> None:
    await add_run(office, error="lỗi từ tháng trước")
    await office.db.execute("UPDATE runs SET finished_at = '2020-01-01T00:00:00+00:00'")
    ticket = await office.self_improve.review("lịch")
    assert ticket is not None and "lỗi từ tháng trước" in ticket.description


async def test_it_does_not_wait_behind_a_persons_ticket(office: Office) -> None:
    project = await office.self_improve.project()
    theirs = await office.tickets.create("việc của người", project_id=project.id)
    await office.stages.start(theirs.id, template="code", by="user")
    await add_run(office, error="boom")
    ticket = await office.self_improve.review("thử")
    assert ticket.status != TicketStatus.BLOCKED
    assert await office.tickets.queue_blockers(ticket.id) == []


async def test_the_driver_takes_a_queued_self_ticket_out_of_the_queue(office: Office) -> None:
    project = await office.self_improve.project()
    await office.projects.set_one_at_a_time(project.id, True)  # off by default since AO-47
    theirs = await office.tickets.create("việc của người", project_id=project.id)
    await office.stages.start(theirs.id, template="code", by="user")
    ticket = await office.tickets.create("Tự cải tiến: cũ", project_id=project.id, created_by="self-improve")
    await office.stages.start(ticket.id, template="code", by="self-improve")
    assert (await office.tickets.get(ticket.id)).status == TicketStatus.BLOCKED, "the project runs one ticket at a time"
    await office.db.execute("INSERT INTO self_improve(ticket_id, reason, state, created_at, updated_at) VALUES (?, 'cũ', 'open', ?, ?)",
                            (ticket.id, utcnow(), utcnow()))
    await office.self_improve.tick()
    assert (await office.tickets.get(ticket.id)).status != TicketStatus.BLOCKED


async def test_a_merge_on_a_ticket_that_closed_at_once_still_restarts_the_office(office: Office, monkeypatch) -> None:
    await add_run(office, error="boom")
    ticket = await office.self_improve.review("thử")
    repo = Path((await office.self_improve.project()).path)
    (repo / "app.py").write_text("print('v2')\n", encoding="utf-8")
    git(repo, "commit", "-am", "v2")
    after = git(repo, "rev-parse", "HEAD")
    await office.tickets.add_work_product(ticket.id, "merge", after[:7], {"sha": after})
    await office.db.execute("UPDATE tickets SET status = 'done' WHERE id = ?", (ticket.id,))
    monkeypatch.setenv(SUPERVISED_ENV, "1")
    monkeypatch.setattr(type(office.scheduler), "running", property(lambda s: {}))
    await office.self_improve.tick()
    assert office.exit_code == RESTART_EXIT and (await office.self_improve.rows())[0]["state"] == "restarting"


# ---- the restart after a merge of any other ticket to the office's own code (AO-74) -------------------------------


async def merge_persons_ticket(office: Office, files: dict[str, str]) -> tuple[Ticket, str]:
    """A person's ticket of the office's project whose branch changes `files`, merged with the merge button's code."""
    project = await office.self_improve.project()
    repo = Path(project.path)
    ticket = await office.tickets.create("Sửa ngưỡng tín hiệu tự cải tiến", project_id=project.id)
    git(repo, "checkout", "-q", "-b", branch_name(ticket))
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "change")
    git(repo, "checkout", "-q", "main")
    result = await office.merges.merge(ticket.key, by="user")
    return ticket, result["sha"]


async def comments_of(office: Office, ticket_id: int) -> list[str]:
    return [row["body"] for row in await office.db.fetchall("SELECT body FROM comments WHERE ticket_id = ? ORDER BY id", (ticket_id,))]


async def test_ac1_a_persons_merge_to_src_mimions_holds_the_queue_while_runs_are_in_progress(office: Office, monkeypatch) -> None:
    await merge_persons_ticket(office, {"src/mimions/services/selfimprove.py": "MIN_SIGNALS = 3\n"})
    monkeypatch.setenv(SUPERVISED_ENV, "1")
    monkeypatch.setattr(type(office.scheduler), "running", property(lambda s: {"run_x": "busy"}))

    await office.self_improve.tick()

    assert office.scheduler.hold is not None
    assert not office.exit_requested.is_set()


async def test_ac1_a_persons_merge_to_src_mimions_restarts_the_office_once_runs_are_over(office: Office, monkeypatch) -> None:
    ticket, sha = await merge_persons_ticket(office, {"src/mimions/services/selfimprove.py": "MIN_SIGNALS = 3\n"})
    office.settings.self_improve.enabled = False
    monkeypatch.setenv(SUPERVISED_ENV, "1")
    monkeypatch.setattr(type(office.scheduler), "running", property(lambda s: {}))

    await office.self_improve.tick()

    assert office.exit_code == RESTART_EXIT
    marker = json.loads((office.settings.data_dir / MARKER).read_text(encoding="utf-8"))
    assert (marker["ticket_id"], marker["after"], marker["own"]) == (ticket.id, sha, False)
    assert (await comments_of(office, ticket.id))[-1] == f"Đã merge {sha[:8]}: office khởi động lại để chạy bản mới."


async def test_ac1_a_persons_merge_then_a_self_improvement_merge_restart_once_from_before_both(office: Office, monkeypatch) -> None:
    repo = Path((await office.self_improve.project()).path)
    before_both = git(repo, "rev-parse", "HEAD")
    persons, _sha = await merge_persons_ticket(office, {"src/mimions/services/merges.py": "TIMEOUT = 60\n"})
    await add_run(office, error="boom")
    own = await office.self_improve.review("thử")
    (repo / "app.py").write_text("print('v2')\n", encoding="utf-8")
    git(repo, "commit", "-qam", "v2")
    head = git(repo, "rev-parse", "HEAD")
    await office.tickets.add_work_product(own.id, "merge", head[:7], {"sha": head})
    monkeypatch.setenv(SUPERVISED_ENV, "1")
    monkeypatch.setattr(type(office.scheduler), "running", property(lambda s: {}))

    await office.self_improve.tick()

    marker = json.loads((office.settings.data_dir / MARKER).read_text(encoding="utf-8"))
    assert (marker["ticket_id"], marker["before"], marker["after"], marker["others"]) == (own.id, before_both, head, [persons.id])


async def test_ac1_a_persons_merge_without_the_supervisor_asks_once_for_a_restart_by_hand(office: Office, monkeypatch) -> None:
    ticket, _sha = await merge_persons_ticket(office, {"src/mimions/app.py": "VERSION = 2\n"})
    monkeypatch.delenv(SUPERVISED_ENV, raising=False)

    await office.self_improve.tick()
    await office.self_improve.tick()

    assert not office.exit_requested.is_set()
    assert office.scheduler.hold is None
    assert [c for c in await comments_of(office, ticket.id) if "khởi động lại office" in c] == [
        "Đã merge. Office không chạy dưới `mimions supervise` nên không tự restart: khởi động lại office để chạy bản mới."
    ]


@pytest.mark.parametrize("files", [{"tests/test_selfimprove.py": "def test_x():\n    pass\n"}, {"docs/restart.md": "# Restart\n"}])
async def test_ac2_a_merge_outside_src_mimions_does_not_restart(office: Office, monkeypatch, files: dict[str, str]) -> None:
    await merge_persons_ticket(office, files)
    monkeypatch.setenv(SUPERVISED_ENV, "1")
    monkeypatch.setattr(type(office.scheduler), "running", property(lambda s: {}))

    await office.self_improve.tick()

    assert office.scheduler.hold is None
    assert not office.exit_requested.is_set()


async def test_ac2_a_merge_on_another_project_does_not_restart(office: Office, tmp_path, monkeypatch) -> None:
    repo = build_repo(tmp_path / "leave", {"src/mimions/app.py": "v1\n"})
    other = await office.projects.create("leave", path=str(repo), access=ProjectAccess.WORKTREE)
    ticket = await office.tickets.create("Sửa đơn nghỉ phép", project_id=other.id)
    (repo / "src/mimions/app.py").write_text("v2\n", encoding="utf-8")
    git(repo, "commit", "-qam", "v2")
    monkeypatch.setenv(SUPERVISED_ENV, "1")
    monkeypatch.setattr(type(office.scheduler), "running", property(lambda s: {}))

    await office.self_improve.after_merge(ticket, other, git(repo, "rev-parse", "HEAD"))
    await office.self_improve.tick()

    assert office.scheduler.hold is None
    assert not office.exit_requested.is_set()


async def test_ac3_the_next_start_after_a_persons_merge_comments_and_adds_no_self_improve_row(office: Office) -> None:
    project = await office.self_improve.project()
    ticket = await office.tickets.create("Sửa ngưỡng tín hiệu tự cải tiến", project_id=project.id)
    marker = {"ticket_id": ticket.id, "before": "a" * 40, "after": "b" * 40, "own": False}
    (office.settings.data_dir / MARKER).write_text(json.dumps(marker), encoding="utf-8")

    await office.self_improve.after_start()

    assert (await comments_of(office, ticket.id))[-1] == "✅ Office đã chạy bản mới bbbbbbbb."
    assert await office.self_improve.rows() == []


async def test_ac3_a_rolled_back_persons_merge_comments_the_error_and_reopens_no_stage(office: Office, monkeypatch) -> None:
    project = await office.self_improve.project()
    ticket = await office.tickets.create("Sửa ngưỡng tín hiệu tự cải tiến", project_id=project.id)
    data = office.settings.data_dir
    (data / MARKER).write_text(json.dumps({"ticket_id": ticket.id, "before": "a" * 40, "after": "b" * 40, "own": False}), encoding="utf-8")
    (data / RESULT).write_text(json.dumps({"rolled_back": True, "reason": "ImportError: cannot import name 'MIN_SIGNALS'"}), encoding="utf-8")
    reopened = []
    monkeypatch.setattr(office.stages, "reopen", lambda ref, target, reason, by: _done(reopened.append(target)))

    await office.self_improve.after_start()

    assert (await comments_of(office, ticket.id))[-1] == (
        "↩️ Bản mới không chạy được nên đã quay về aaaaaaaa.\n\n```\nImportError: cannot import name 'MIN_SIGNALS'\n```"
    )
    assert reopened == []
    assert await office.self_improve.rows() == []


async def test_ac3_a_rollback_after_two_persons_merges_is_told_on_the_first_ticket_too(office: Office) -> None:
    project = await office.self_improve.project()
    first = await office.tickets.create("Sửa ngưỡng tín hiệu tự cải tiến", project_id=project.id)
    second = await office.tickets.create("Sửa thời gian chờ merge", project_id=project.id)
    data = office.settings.data_dir
    marker = {"ticket_id": second.id, "before": "a" * 40, "after": "b" * 40, "own": False, "others": [first.id]}
    (data / MARKER).write_text(json.dumps(marker), encoding="utf-8")
    (data / RESULT).write_text(json.dumps({"rolled_back": True, "reason": "ImportError: cannot import name 'TIMEOUT'"}), encoding="utf-8")

    await office.self_improve.after_start()

    assert (await comments_of(office, first.id))[-1] == (
        "↩️ Bản mới không chạy được nên đã quay về aaaaaaaa.\n\n```\nImportError: cannot import name 'TIMEOUT'\n```"
    )
