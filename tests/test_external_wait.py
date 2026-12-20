"""AO-56: an external check with a `trigger` starts a job on the client's tool (Jenkins…) at stage_complete, ends the
AI's turn, and a background watcher asks the tool about the job until it ends or runs past its deadline. The CI server
is an httpx.MockTransport in this process; the MCP server and the CLI are the small scripts of the AO-37 tests. Time is
a clock the test moves, never the machine's."""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from mimions.adapters import registry
from mimions.app import Office
from mimions.config import Settings
from mimions.domain.errors import Conflict
from mimions.domain.work import InteractionKind, TicketStatus
from mimions.ports.connection import ConnectionSpec
from mimions.services import external_checks
from mimions.services.checks import ProfileError, check_profile
from mimions.services.external_wait import ExternalWaitWatcher

from .fakes import FakeRuntime
from .seed import IDENT, git, seed_db
from .test_external_checks import BRANCH, EXAMPLES, FakeApi, ai_run, make_tool, project_ticket
from .test_quality import repo_project

FAKE_TOKEN = "tok-jenkins-7f3a9c"
CI_URL = "https://ci.acme.test"
CONNECTION = {"base_url": CI_URL, "auth": "bearer", "recognize": [r"(?P<ref>JOB-\d+)"], "fetch": {"path": "/jobs/{ref}"}}


class Clock:
    """The office's clock in these tests: 09:10 on the machine's own time zone until a test moves it."""

    def __init__(self) -> None:
        self.at = datetime(2026, 12, 20, 9, 10).astimezone()

    def __call__(self) -> datetime:
        return self.at

    def forward(self, **delta: float) -> None:
        self.at += timedelta(**delta)


class FakeCi:
    """A CI server: POST /builds starts job 41, 42… ; GET /builds/<n> answers `state` (a dict, a response or an error)."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.next_job = 41
        self.start_error: Any = None  # a response or an error instead of a started job
        self.started_body: dict[str, Any] = {}
        self.state: Any = {"state": "BUILDING"}
        self.transport = httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        answer: Any = self.state
        if request.method == "POST":
            answer = self.start_error
            if answer is None:
                answer = httpx.Response(201, json={"id": self.next_job, **self.started_body})
                self.next_job += 1
        if isinstance(answer, Exception):
            raise answer
        return answer if isinstance(answer, httpx.Response) else httpx.Response(200, json=answer)

    def starts(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.method == "POST"]

    def polls(self) -> list[str]:
        return [r.url.path for r in self.requests if r.method == "GET"]


def jenkins_check(**trigger: Any) -> dict[str, Any]:
    start = {"method": "POST", "path": "/builds", "query": {"branch": "{branch}", "commit": "{commit}", "pr": "{pr}"}}
    return {
        "name": "jenkins",
        "connection": "jenkins",
        "trigger": {"request": start, "job_path": "$.id", "running_values": ["BUILDING"], **trigger},
        "request": {"path": "/builds/{job}"},
        "status_path": "$.state",
        "pass_values": ["SUCCESS"],
        "issues_path": "$.errors",
        "issue": {"message": "$.message", "file": "$.file", "line": "$.line"},
    }


def failure(count: int, *, message: str = "test_refund_limit failed") -> dict[str, Any]:
    return {"state": "FAILURE", "errors": [{"message": f"{message} {n}", "file": f"tests/test_m{n}.py", "line": n} for n in range(1, count + 1)]}


async def _no_sleep(_seconds: float) -> None:
    return None


@pytest.fixture
def ci(monkeypatch: pytest.MonkeyPatch) -> FakeCi:
    """Every http connection the office builds talks to this fake CI server, and retries at once."""
    fake = FakeCi()
    real = registry.build

    def build(spec: ConnectionSpec, secret: dict[str, str], **kwargs: Any) -> Any:
        if spec.use != "http":
            return real(spec, secret, **kwargs)
        adapter = real(spec, secret, transport=fake.transport)
        adapter.http.sleep = _no_sleep
        return adapter

    monkeypatch.setattr(registry, "build", build)
    return fake


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
async def office(tmp_path: Path, clock: Clock) -> AsyncIterator[Office]:
    o = Office(Settings(data_dir=tmp_path / "home", approval_wait_s=0.05, ai_review=False, check_round_limit=0, auto_pr=False), runtime=FakeRuntime(scripts=[]))
    seed_db(o.settings.db_path)
    await o.open()
    o.external_wait.clock = clock
    yield o
    await o.close()


async def pr_ticket(office: Office, tmp_path: Path, check: dict[str, Any] | None = None, *, write: bool = True) -> tuple[int, Path]:
    """A code ticket at stage pr with PR #7, assigned to the AI and held by its run, its project declaring the check."""
    await office.connections.save(ConnectionSpec(id="jenkins", use="http", config=CONNECTION, write=write), secret={"token": FAKE_TOKEN})
    ticket_id, repo = await project_ticket(office, tmp_path, [check or jenkins_check()])
    await office.tickets.assign(ticket_id, (await office.ensure_ai()).id, by="user")
    run_id = await ai_run(office, ticket_id)
    await office.db.execute("UPDATE tickets SET stage = 'pr', status = 'in_progress', checkout_run_id = ? WHERE id = ?", (run_id, ticket_id))
    return ticket_id, repo


async def complete(office: Office, ticket_id: int, repo: Path) -> dict[str, Any]:
    return await office.stages.complete(ticket_id, run_id=await ai_run(office, ticket_id), summary="Mở PR #7 cho hạn mức hoàn tiền", workspace=repo)


async def waiting_since_0910(office: Office, ci: FakeCi, tmp_path: Path, check: dict[str, Any] | None = None) -> int:
    """A ticket whose job 41 was started at 09:10 and is waited for."""
    ticket_id, repo = await pr_ticket(office, tmp_path, check)
    await complete(office, ticket_id, repo)
    return ticket_id


async def kept(office: Office, ticket_id: int) -> dict[str, Any]:
    srun = await office.stages.current_run(await office.tickets.get(ticket_id))
    return srun.waiting.get("ext:jenkins", {}) if srun else {}


async def check_line(office: Office, ticket_id: int) -> dict[str, Any]:
    srun = await office.stages.current_run(await office.tickets.get(ticket_id))
    return next(c for c in srun.checks if c["id"] == "ext:jenkins")


async def wakes(office: Office, ticket_id: int) -> list[dict[str, Any]]:
    """Every reason the ticket's AI was woken for, oldest first (pending wakes are merged into one row)."""
    rows = await office.db.fetchall("SELECT payload_json FROM wake_requests WHERE ticket_id = ? ORDER BY id", (ticket_id,))
    return [reason for r in rows for reason in json.loads(r["payload_json"]).get("reasons", [])]


async def cards(office: Office, ticket_id: int) -> list[Any]:
    return [i for i in await office.interactions.pending(ticket_id=ticket_id) if i.kind == InteractionKind.EXTERNAL_TIMEOUT]


async def comments(office: Office, ticket_id: int) -> list[str]:
    return [c.body for c in await office.tickets.comments(ticket_id, limit=200)]


# ---- AC-1.1: stage_complete starts the job once and ends the AI's turn ---------------------------------------------------


async def test_ac1_1_stage_complete_says_waiting_for_the_check(office: Office, ci: FakeCi, tmp_path: Path) -> None:
    ticket_id, repo = await pr_ticket(office, tmp_path)

    out = await complete(office, ticket_id, repo)

    assert out["waiting"] == ["ext:jenkins"]


async def test_ac1_1_job_is_started_once_with_branch_commit_and_pr(office: Office, ci: FakeCi, tmp_path: Path) -> None:
    ticket_id, repo = await pr_ticket(office, tmp_path)

    await complete(office, ticket_id, repo)

    [start] = ci.starts()
    assert dict(start.url.params) == {"branch": BRANCH, "commit": git(repo, "rev-parse", "HEAD"), "pr": "7"}


async def test_ac1_1_the_ai_run_ends_and_lets_go_of_the_ticket(office: Office, ci: FakeCi, tmp_path: Path) -> None:
    ticket_id, repo = await pr_ticket(office, tmp_path)

    await complete(office, ticket_id, repo)

    ticket = await office.tickets.get(ticket_id)
    assert await ai_run(office, ticket_id) in office.stages.finished_runs
    assert (ticket.status, ticket.checkout_run_id) == (TicketStatus.IN_PROGRESS, None)


@pytest.mark.parametrize("use", ["mcp", "command"])
async def test_ac1_1_mcp_and_command_triggers_start_the_job_once(office: Office, tmp_path: Path, use: str) -> None:
    tool = make_tool(use, tmp_path / "tool", FakeApi())
    tool.answer({"id": 5, "projectStatus": {"status": "BUILDING"}})
    call = {k: v for k, v in tool.check.items() if k in ("tool", "args", "argv")}
    check = {**tool.check, "trigger": {**call, "job_path": "$.id"}}
    await office.connections.save(ConnectionSpec(id="sonar", use=use, config=tool.connection, write=True), secret=tool.secret)
    ticket_id, repo = await project_ticket(office, tmp_path, [check])
    await office.db.execute("UPDATE tickets SET stage = 'pr' WHERE id = ?", (ticket_id,))

    out = await complete(office, ticket_id, repo)

    assert (out["waiting"], tool.calls()) == (["ext:sonar"], 1)


async def test_ac1_1_check_without_trigger_asks_at_once_and_does_not_wait(office: Office, ci: FakeCi, tmp_path: Path) -> None:
    check = {k: v for k, v in jenkins_check().items() if k != "trigger"} | {"request": {"path": "/builds/last"}}
    ci.state = {"state": "SUCCESS"}
    ticket_id, repo = await pr_ticket(office, tmp_path, check)

    out = await complete(office, ticket_id, repo)

    assert "waiting" not in out
    assert [(c["id"], c["status"]) for c in out["checks"] if c["id"] == "ext:jenkins"] == [("ext:jenkins", "passed")]


# ---- AC-1.2: the activity says what the office waits for -------------------------------------------------------------------


async def test_ac1_2_activity_says_waiting_for_jenkins_since_and_until(office: Office, ci: FakeCi, tmp_path: Path) -> None:
    ticket_id = await waiting_since_0910(office, ci, tmp_path)

    said = await comments(office, ticket_id)

    assert "⏳ đang chờ jenkins… (từ 09:10, hạn 09:40)" in said


async def test_ac1_2_longest_deadline_of_240_minutes_ends_at_1310(office: Office, ci: FakeCi, tmp_path: Path) -> None:
    ticket_id = await waiting_since_0910(office, ci, tmp_path, jenkins_check(timeout_min=240))

    said = await comments(office, ticket_id)

    assert "⏳ đang chờ jenkins… (từ 09:10, hạn 13:10)" in said


# ---- AC-1.3: a passing job carries the stage on without the AI ---------------------------------------------------------------


async def test_ac1_3_passing_job_completes_the_stage(office: Office, ci: FakeCi, tmp_path: Path, clock: Clock) -> None:
    ticket_id = await waiting_since_0910(office, ci, tmp_path)
    srun = await office.stages.current_run(await office.tickets.get(ticket_id))
    ci.state = {"state": "SUCCESS"}
    clock.forward(seconds=30)

    await office.external_wait.poll()

    assert (await office.stages.get_run(srun.id)).outcome == "completed"


async def test_ac1_3_passing_job_waits_at_the_merge_gate_like_stage_complete(office: Office, ci: FakeCi, tmp_path: Path, clock: Clock) -> None:
    ticket_id = await waiting_since_0910(office, ci, tmp_path)
    ci.state = {"state": "SUCCESS"}
    clock.forward(seconds=30)

    await office.external_wait.poll()

    assert (await office.tickets.get(ticket_id)).status == TicketStatus.IN_REVIEW


async def test_ac1_3_passing_job_does_not_wake_the_ai(office: Office, ci: FakeCi, tmp_path: Path, clock: Clock) -> None:
    ticket_id = await waiting_since_0910(office, ci, tmp_path)
    before = await wakes(office, ticket_id)
    ci.state = {"state": "SUCCESS"}
    clock.forward(seconds=30)

    await office.external_wait.poll()

    assert await wakes(office, ticket_id) == before


# ---- AC-1.4: a failing job wakes the AI with the issues and counts a round ----------------------------------------------------


async def test_ac1_4_failing_job_wakes_the_ai_with_its_three_issues(office: Office, ci: FakeCi, tmp_path: Path, clock: Clock) -> None:
    ticket_id = await waiting_since_0910(office, ci, tmp_path)
    ci.state = failure(3)
    clock.forward(seconds=30)

    await office.external_wait.poll()

    payload = (await wakes(office, ticket_id))[-1]
    assert payload["external"] == "ext:jenkins"
    assert payload["issues"] == (
        "- tests/test_m1.py:1 test_refund_limit failed 1\n- tests/test_m2.py:2 test_refund_limit failed 2\n- tests/test_m3.py:3 test_refund_limit failed 3"
    )


async def test_ac1_4_failing_job_counts_one_round(office: Office, ci: FakeCi, tmp_path: Path, clock: Clock) -> None:
    ticket_id = await waiting_since_0910(office, ci, tmp_path)
    ci.state = failure(3)
    clock.forward(seconds=30)

    await office.external_wait.poll()

    srun = await office.stages.current_run(await office.tickets.get(ticket_id))
    assert [r["failed"] for r in srun.rounds] == [["ext:jenkins"]]


async def test_ac1_4_twenty_five_issues_send_twenty_and_say_five_are_left(office: Office, ci: FakeCi, tmp_path: Path, clock: Clock) -> None:
    ticket_id = await waiting_since_0910(office, ci, tmp_path)
    ci.state = failure(25)
    clock.forward(seconds=30)

    await office.external_wait.poll()

    issues = (await wakes(office, ticket_id))[-1]["issues"]
    assert (issues.count("test_refund_limit failed"), issues.splitlines()[-1]) == (20, "còn 5 lỗi")
    assert len(issues) <= 4000


# ---- AC-1.5: a running job is waited for -------------------------------------------------------------------------------------


async def test_ac1_5_building_job_stays_waiting_without_wake_or_card(office: Office, ci: FakeCi, tmp_path: Path, clock: Clock) -> None:
    ticket_id = await waiting_since_0910(office, ci, tmp_path)
    before = await wakes(office, ticket_id)
    ci.state = {"state": "BUILDING"}
    clock.forward(seconds=30)

    await office.external_wait.poll()

    assert ((await check_line(office, ticket_id))["status"], await wakes(office, ticket_id), await cards(office, ticket_id)) == ("waiting", before, [])


async def test_ac1_5_unknown_status_is_a_failure_not_a_running_job(office: Office, ci: FakeCi, tmp_path: Path, clock: Clock) -> None:
    ticket_id = await waiting_since_0910(office, ci, tmp_path)
    ci.state = {"state": "ABORTED"}
    clock.forward(seconds=30)

    await office.external_wait.poll()

    assert (await check_line(office, ticket_id))["status"] == "failed"
    assert (await wakes(office, ticket_id))[-1]["external"] == "ext:jenkins"


async def test_ac1_5_job_is_not_asked_before_poll_s_has_passed(office: Office, ci: FakeCi, tmp_path: Path, clock: Clock) -> None:
    await waiting_since_0910(office, ci, tmp_path)
    clock.forward(seconds=29)

    await office.external_wait.poll()

    assert ci.polls() == []


# ---- AC-2.1: a job past its deadline is a card for a person ---------------------------------------------------------------------


async def test_ac2_1_one_second_before_the_deadline_the_job_is_still_waited_for(office: Office, ci: FakeCi, tmp_path: Path, clock: Clock) -> None:
    ticket_id = await waiting_since_0910(office, ci, tmp_path)
    clock.forward(minutes=29, seconds=59)

    await office.external_wait.poll()

    assert ((await check_line(office, ticket_id))["status"], await cards(office, ticket_id)) == ("waiting", [])


async def test_ac2_1_one_second_past_the_deadline_opens_a_card_without_waking_the_ai(office: Office, ci: FakeCi, tmp_path: Path, clock: Clock) -> None:
    ticket_id = await waiting_since_0910(office, ci, tmp_path)
    before = await wakes(office, ticket_id)
    clock.forward(minutes=30, seconds=1)

    await office.external_wait.poll()

    [card] = await cards(office, ticket_id)
    assert card.payload["reason"].startswith("công cụ của jenkins không trả lời được: quá hạn 30 phút mà job 41 chưa xong")
    assert (await wakes(office, ticket_id), (await office.tickets.get(ticket_id)).status) == (before, TicketStatus.IN_REVIEW)


async def timed_out(office: Office, ci: FakeCi, tmp_path: Path, clock: Clock) -> tuple[int, Any]:
    ticket_id = await waiting_since_0910(office, ci, tmp_path)
    clock.forward(minutes=30, seconds=1)
    await office.external_wait.poll()
    [card] = await cards(office, ticket_id)
    return ticket_id, card


async def test_ac2_1_wait_more_gives_one_more_deadline_from_the_answer(office: Office, ci: FakeCi, tmp_path: Path, clock: Clock) -> None:
    ticket_id, card = await timed_out(office, ci, tmp_path, clock)
    clock.forward(minutes=5)

    await office.answer(card.id, {"choice": "wait"}, by="user")

    entry = await kept(office, ticket_id)
    assert (entry["job"], datetime.fromisoformat(entry["until"])) == ("41", datetime(2026, 12, 20, 10, 15, 1).astimezone())


async def test_ac2_1_wait_more_then_a_pass_completes_the_stage(office: Office, ci: FakeCi, tmp_path: Path, clock: Clock) -> None:
    ticket_id, card = await timed_out(office, ci, tmp_path, clock)
    await office.answer(card.id, {"choice": "wait"}, by="user")
    ci.state = {"state": "SUCCESS"}
    clock.forward(seconds=30)

    await office.external_wait.poll()

    assert (await check_line(office, ticket_id))["status"] == "passed"


async def test_ac2_1_waive_completes_the_stage(office: Office, ci: FakeCi, tmp_path: Path, clock: Clock) -> None:
    ticket_id, card = await timed_out(office, ci, tmp_path, clock)
    srun = await office.stages.current_run(await office.tickets.get(ticket_id))

    await office.answer(card.id, {"choice": "waive", "note": "Jenkins bảo trì"}, by="user")

    assert (await office.stages.get_run(srun.id)).outcome == "completed"


async def test_ac2_1_start_again_starts_a_new_job_for_the_same_commit(office: Office, ci: FakeCi, tmp_path: Path, clock: Clock) -> None:
    ticket_id, card = await timed_out(office, ci, tmp_path, clock)

    await office.answer(card.id, {"choice": "again"}, by="user")

    assert (len(ci.starts()), (await kept(office, ticket_id))["job"]) == (2, "42")


async def test_ac2_1_a_card_answered_twice_is_refused(office: Office, ci: FakeCi, tmp_path: Path, clock: Clock) -> None:
    ticket_id, card = await timed_out(office, ci, tmp_path, clock)
    await office.answer(card.id, {"choice": "wait"}, by="user")

    with pytest.raises(Conflict):
        await office.answer(card.id, {"choice": "again"}, by="user")

    assert (len(ci.starts()), (await kept(office, ticket_id))["job"]) == (1, "41")


# ---- AC-2.2: a job that cannot be started is a card, nothing is waited for -----------------------------------------------------


@pytest.mark.parametrize(
    "error",
    [httpx.Response(503, text="maintenance"), httpx.ConnectError("connection refused"), httpx.Response(403, text="no")],
    ids=["503", "unreachable", "403"],
)
async def test_ac2_2_job_that_cannot_start_is_a_tool_error_card_and_nothing_waits(office: Office, ci: FakeCi, tmp_path: Path, error: Any) -> None:
    ci.start_error = error
    ticket_id, repo = await pr_ticket(office, tmp_path)

    out = await complete(office, ticket_id, repo)

    pending = [i.kind for i in await office.interactions.pending(ticket_id=ticket_id)]
    assert (out["tool_failed"], await kept(office, ticket_id)) == (["ext:jenkins"], {})
    assert InteractionKind.WAIVE_CHECK in pending


# ---- AC-2.3: a network error while polling is asked again ----------------------------------------------------------------------


async def test_ac2_3_network_error_before_the_deadline_keeps_waiting(office: Office, ci: FakeCi, tmp_path: Path, clock: Clock) -> None:
    ticket_id = await waiting_since_0910(office, ci, tmp_path)
    ci.state = httpx.ConnectError("connection reset")
    clock.forward(seconds=30)

    await office.external_wait.poll()

    assert ((await check_line(office, ticket_id))["status"], await cards(office, ticket_id)) == ("waiting", [])


async def test_ac2_3_after_a_network_error_the_next_poll_reads_the_pass(office: Office, ci: FakeCi, tmp_path: Path, clock: Clock) -> None:
    ticket_id = await waiting_since_0910(office, ci, tmp_path)
    ci.state = httpx.ConnectError("connection reset")
    clock.forward(seconds=30)
    await office.external_wait.poll()
    ci.state = {"state": "SUCCESS"}
    clock.forward(seconds=30)

    await office.external_wait.poll()

    assert (await check_line(office, ticket_id))["status"] == "passed"


async def test_ac2_3_network_error_past_the_deadline_opens_the_card(office: Office, ci: FakeCi, tmp_path: Path, clock: Clock) -> None:
    ticket_id = await waiting_since_0910(office, ci, tmp_path)
    ci.state = httpx.ConnectError("connection reset")
    clock.forward(minutes=30, seconds=1)

    await office.external_wait.poll()

    assert len(await cards(office, ticket_id)) == 1


# ---- AC-2.4: a restart asks about the same job with the same deadline ------------------------------------------------------------


async def test_ac2_4_a_new_watcher_asks_about_the_stored_job(office: Office, ci: FakeCi, tmp_path: Path, clock: Clock) -> None:
    await waiting_since_0910(office, ci, tmp_path)
    after_restart = ExternalWaitWatcher(office)
    after_restart.clock = clock
    clock.forward(seconds=30)

    await after_restart.poll()

    assert ci.polls() == ["/builds/41"]


async def test_ac2_4_a_new_watcher_keeps_the_stored_deadline(office: Office, ci: FakeCi, tmp_path: Path, clock: Clock) -> None:
    ticket_id = await waiting_since_0910(office, ci, tmp_path)
    after_restart = ExternalWaitWatcher(office)
    after_restart.clock = clock
    clock.forward(minutes=30, seconds=1)

    await after_restart.poll()

    assert len(await cards(office, ticket_id)) == 1


async def test_ac2_4_cancelled_ticket_is_not_asked_about_any_more(office: Office, ci: FakeCi, tmp_path: Path, clock: Clock) -> None:
    ticket_id = await waiting_since_0910(office, ci, tmp_path)
    await office.db.execute("UPDATE tickets SET status = 'cancelled' WHERE id = ?", (ticket_id,))
    clock.forward(seconds=30)

    await office.external_wait.poll()

    assert ci.polls() == []


# ---- AC-3.1: only a connection that may write starts a job ---------------------------------------------------------------------


async def test_ac3_1_read_only_connection_is_a_tool_error_and_calls_nothing(office: Office, ci: FakeCi, tmp_path: Path) -> None:
    ticket_id, repo = await pr_ticket(office, tmp_path, write=False)

    out = await complete(office, ticket_id, repo)

    [line] = [c for c in out["checks"] if c["id"] == "ext:jenkins"]
    assert "kết nối jenkins chưa cho phép ghi" in line["summary"]
    assert (out["tool_failed"], ci.requests) == (["ext:jenkins"], [])


async def test_ac3_1_starting_a_job_is_written_to_the_audit_log(office: Office, ci: FakeCi, tmp_path: Path) -> None:
    await waiting_since_0910(office, ci, tmp_path)

    rows = await office.db.fetchall("SELECT target, outcome, detail_json FROM audit_log WHERE action = 'external:trigger'")

    assert [(r["target"], r["outcome"], json.loads(r["detail_json"])["job"]) for r in rows] == [("ext:jenkins", "started", "41")]


# ---- AC-3.2: the connection's secret never leaves it ---------------------------------------------------------------------------


async def test_ac3_2_secret_echoed_by_the_tool_reaches_no_wake_comment_or_log(
    office: Office, ci: FakeCi, tmp_path: Path, clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    ticket_id = await waiting_since_0910(office, ci, tmp_path)
    ci.state = failure(1, message=f"login with {FAKE_TOKEN} failed")
    clock.forward(seconds=30)

    await office.external_wait.poll()

    seen = "\n".join([json.dumps(await wakes(office, ticket_id), ensure_ascii=False), *await comments(office, ticket_id), caplog.text])
    assert "login with" in seen
    assert FAKE_TOKEN not in seen


async def test_ac3_2_secret_in_the_start_answer_is_not_in_the_output_file(office: Office, ci: FakeCi, tmp_path: Path) -> None:
    ci.started_body = {"queued_by": FAKE_TOKEN}
    await waiting_since_0910(office, ci, tmp_path)

    files = [p.read_text(encoding="utf-8") for p in office.settings.runs_dir.rglob("*") if p.is_file()]

    assert any("queued_by" in text for text in files)
    assert not any(FAKE_TOKEN in text for text in files)


# ---- AC-3.3: one job per commit ---------------------------------------------------------------------------------------------------


async def test_ac3_3_same_commit_reuses_the_result_without_starting_again(office: Office, ci: FakeCi, tmp_path: Path, clock: Clock) -> None:
    ticket_id, repo = await pr_ticket(office, tmp_path)
    await complete(office, ticket_id, repo)
    ci.state = failure(1)
    clock.forward(seconds=30)
    await office.external_wait.poll()

    out = await complete(office, ticket_id, repo)

    assert ([f["id"] for f in out["failed"]], len(ci.starts())) == (["ext:jenkins"], 1)


async def test_ac3_3_new_head_commit_starts_a_new_job(office: Office, ci: FakeCi, tmp_path: Path) -> None:
    ticket_id, repo = await pr_ticket(office, tmp_path)
    await complete(office, ticket_id, repo)
    (repo / "refund.py").write_text("LIMIT = 5\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, *IDENT, "commit", "-q", "-m", "Fix refund limit")

    await complete(office, ticket_id, repo)

    assert [dict(r.url.params)["commit"] for r in ci.starts()][-1] == git(repo, "rev-parse", "HEAD")
    assert len(ci.starts()) == 2


# ---- AC-4.1: a trigger that cannot work is refused when saved -------------------------------------------------------------------


def _profile(**trigger: Any) -> dict[str, Any]:
    return {"external_checks": [jenkins_check(**trigger)]}


def test_ac4_1_trigger_without_poll_s_and_timeout_min_gets_30_and_30() -> None:
    [check] = external_checks.parse(_profile())

    assert (check.trigger.poll_s, check.trigger.timeout_min) == (30, 30)


@pytest.mark.parametrize(("changes", "accepted"), [({"timeout_min": 240}, True), ({"poll_s": 15}, True)], ids=["timeout-240", "poll-15"])
def test_ac4_1_limits_themselves_are_accepted(changes: dict[str, Any], accepted: bool) -> None:
    check_profile(_profile(**changes))

    assert accepted


@pytest.mark.parametrize(
    ("changes", "named"),
    [
        ({"colour": "red"}, "trigger.colour"),
        ({"request": {"method": "POST", "path": "/builds", "headers": {"Authorization": "Bearer abc"}}}, "trigger.request.headers"),
        ({"job_path": ""}, "cần cách lấy id job"),
        ({"timeout_min": 241}, "trigger.timeout_min"),
        ({"poll_s": 14}, "trigger.poll_s"),
        ({"job_pattern": "(?P<job>\\d+"}, "trigger.job_pattern"),
    ],
    ids=["unknown-key", "plain-authorization", "no-job-id", "timeout-241", "poll-14", "bad-pattern"],
)
def test_ac4_1_bad_trigger_is_refused_with_422_naming_the_field(changes: dict[str, Any], named: str) -> None:
    with pytest.raises(ProfileError) as refused:
        check_profile(_profile(**changes))

    assert refused.value.code == 422
    assert named in str(refused.value)


async def test_ac4_1_saving_a_bad_trigger_through_the_project_is_refused_with_422(office: Office, tmp_path: Path) -> None:
    project = await repo_project(office, tmp_path, profile=_profile())

    with pytest.raises(ProfileError) as refused:
        await office.projects.configure(project.id, profile=_profile(poll_s=5))

    assert refused.value.code == 422
    assert (await office.projects.get(project.id)).profile == _profile()


# ---- AC-4.2: the Jenkins example against a fake Jenkins ----------------------------------------------------------------------------


class FakeJenkins:
    """buildWithParameters → 201 with Location /queue/item/41/; the queue item names build 7 once `started`; the build
    answers `result` (None while it runs)."""

    def __init__(self) -> None:
        self.started = False
        self.result: str | None = None
        self.transport = httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path.endswith("/buildWithParameters"):
            return httpx.Response(201, headers={"Location": "https://jenkins.acme.example/queue/item/41/"})
        if path == "/queue/item/41/api/json":
            return httpx.Response(200, json={"executable": {"number": 7}} if self.started else {"why": "Waiting for next available executor"})
        if path == "/job/acme-shop-verify/7/api/json":
            return httpx.Response(200, json={"result": self.result, "url": "https://jenkins.acme.example/job/acme-shop-verify/7/"})
        return httpx.Response(404)


@pytest.mark.parametrize(("result", "last"), [("SUCCESS", "passed"), ("FAILURE", "failed")])
async def test_ac4_2_jenkins_example_waits_while_queued_and_running_then_reads_the_result(
    office: Office, tmp_path: Path, clock: Clock, monkeypatch: pytest.MonkeyPatch, result: str, last: str
) -> None:
    jenkins = FakeJenkins()
    real = registry.build
    monkeypatch.setattr(registry, "build", lambda spec, secret, **kwargs: real(spec, secret, transport=jenkins.transport))
    sample = json.loads((EXAMPLES / "jenkins-build.json").read_text(encoding="utf-8"))
    spec = sample["connection"]
    await office.connections.save(ConnectionSpec(id=spec["id"], use=spec["use"], config=spec["config"], write=spec["write"]), secret={"username": "bot", "password": "api-token-1"})
    ticket_id, repo = await project_ticket(office, tmp_path, sample["external_checks"])
    await office.db.execute("UPDATE tickets SET stage = 'pr' WHERE id = ?", (ticket_id,))
    seen: list[str] = []

    async def step() -> None:
        clock.forward(seconds=30)
        await office.external_wait.poll()
        srun = await office.stages.get_run(run_id)
        seen.append(next(c["status"] for c in srun.checks if c["id"] == "ext:jenkins-build"))

    await complete(office, ticket_id, repo)
    run_id = (await office.stages.current_run(await office.tickets.get(ticket_id))).id
    await step()  # queued
    jenkins.started = True
    await step()  # the queue item names build 7
    await step()  # build 7 runs: result null
    jenkins.result = result
    await step()

    assert seen == ["waiting", "waiting", "waiting", last]


def test_ac4_2_jenkins_example_is_a_valid_profile() -> None:
    sample = json.loads((EXAMPLES / "jenkins-build.json").read_text(encoding="utf-8"))

    [check] = external_checks.parse(sample)

    assert (check.trigger.job_header, check.trigger.follow.job_path) == ("Location", "$.executable.number")
