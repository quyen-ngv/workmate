"""Quality layer: watchdog, diff checks on a real git worktree, the independent reviewer, per-ticket ports,
live changes and evidence artifacts."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from mimions.app import Office
from mimions.config import Settings
from mimions.domain.run import TurnResult, TurnStatus
from mimions.domain.work import ProjectAccess
from mimions.engine.workspace import changes, ticket_env
from mimions.runtimes.base import GateDecision
from mimions.services.checks import CheckResult, parse_coverage

from .fakes import FakeRuntime, TurnCtx
from .seed import copy_repo, seed_db

REQUIREMENTS = "- AC-1: Given a When b Then c\n- AC-2: Given d When e Then f\n"


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True).stdout.strip()


def ok(ctx: TurnCtx, text: str = "") -> TurnResult:
    return TurnResult(status=TurnStatus.COMPLETED, session_id=f"s-{ctx.spec.run_id}", text=text)


@pytest.fixture
def runtime() -> FakeRuntime:
    return FakeRuntime(scripts=[])


@pytest.fixture
async def office(tmp_path, runtime) -> AsyncIterator[Office]:
    # these tests finish a stage many times over to test the checks themselves; the round limit has tests of its own
    # (test_check_rounds.py), so it is off here (AO-23). flaky_rerun, off by default in the settings, is tested here
    o = Office(Settings(data_dir=tmp_path / "home", approval_wait_s=0.05, check_round_limit=0, checks_off=[]), runtime=runtime)
    seed_db(o.settings.db_path)
    await o.open()
    await o.start_notifier()
    yield o
    await o.close()


async def repo_project(office: Office, tmp_path: Path, profile: dict | None = None):
    repo = copy_repo(tmp_path / "svc", {"src/app.py": "def total(x):\n    return x\n"})  # git init/add/commit once per process
    project = await office.projects.create("svc", path=str(repo), access=ProjectAccess.WORKTREE)
    if profile:
        project = await office.projects.configure(project.id, profile=profile)
    return project


async def build_ticket(office: Office, project) -> int:
    ticket = await office.tickets.create("Tổng tiền", description="x", project_id=project.id)
    await office.db.execute("UPDATE tickets SET stage = 'build', stage_template = 'code' WHERE id = ?", (ticket.id,))
    await office.tickets.put_document(ticket.id, "requirements", REQUIREMENTS, author="Mimions", base_revision=None)
    await office.tickets.put_document(ticket.id, "handoff", "pytest", author="Mimions", base_revision=None)
    return ticket.id


async def test_watchdog_stops_a_loop_and_asks_a_developer(office: Office, runtime: FakeRuntime) -> None:
    ticket = await office.tickets.create("Lặp", description="x")
    seen: list[str] = []

    async def loop(ctx: TurnCtx) -> TurnResult:
        for i in range(3):
            await ctx.sink("tool_use", {"tool": "Bash", "input": {"command": "pytest -q tests/test_a.py"}, "id": f"c{i}"})
            await ctx.sink("tool_result", {"id": f"c{i}", "error": True, "text": "1 failed"})
        decision = await ctx.gate.before_tool("Edit", {"file_path": "a.py", "old_string": "a", "new_string": "b"}, None)
        seen.append(decision.decision.value)
        seen.append(decision.reason)
        ask = await ctx.gate.before_tool("mcp__office__ask_human", {"roles": ["dev"], "question": "?"}, None)
        seen.append(ask.decision.value)
        return ok(ctx)

    runtime.scripts.append(loop)
    await office.stages.start(ticket.id, template="code", by="user")
    await office.scheduler.wait_idle(timeout=20)
    assert seen[0] == "deny" and "ask_human" in seen[1] and seen[2] == "allow"
    run = (await office.runs.for_ticket(ticket.id))[0]
    health = [a for a in await office.runs.activities(run.id) if a["kind"] == "health"]
    assert health and "lặp" in health[0]["title"]


async def test_diff_checks_on_a_worktree(office: Office, runtime: FakeRuntime, tmp_path: Path) -> None:
    project = await repo_project(office, tmp_path, profile={"coverage": {"kind": "lcov", "path": "coverage.lcov", "min": 80}})
    ticket_id = await build_ticket(office, project)
    results: list[str] = []

    async def work(ctx: TurnCtx) -> TurnResult:
        ws = ctx.spec.cwd
        (ws / "src" / "app.py").write_text(
            "def total(x, vip=False):\n    print('debug')\n    return x * 2 if vip else x\n", encoding="utf-8"
        )
        (ws / "tests").mkdir(exist_ok=True)
        (ws / "tests" / "test_app.py").write_text("def test_ac1_total():\n    assert True\n", encoding="utf-8")
        (ws / "src" / "conf.py").write_text('API_KEY = "sk-ant-abcdefghijklmnopqrstuvwx"\n', encoding="utf-8")
        await ctx.office("plan_steps", {"steps": ["code"]})
        await ctx.office("step_done", {"index": 1})
        results.append(await ctx.office("stage_complete", {"summary": "x"}))
        # fix: AC-2 test, no print, no secret, coverage report for the changed lines
        (ws / "src" / "app.py").write_text("def total(x, vip=False):\n    return x * 2 if vip else x\n", encoding="utf-8")
        (ws / "tests" / "test_app.py").write_text("def test_ac1_total():\n    assert True\n\n\ndef test_ac2_vip():\n    assert True\n", encoding="utf-8")
        (ws / "src" / "conf.py").write_text("import os\nAPI_KEY = os.environ.get('API_KEY')\n", encoding="utf-8")
        (ws / "coverage.lcov").write_text("SF:src/app.py\nDA:1,1\nDA:2,1\nend_of_record\nSF:src/conf.py\nDA:1,1\nDA:2,1\nend_of_record\n", encoding="utf-8")
        results.append(await ctx.office("stage_complete", {"summary": "đã sửa"}))
        return ok(ctx)

    runtime.scripts.append(work)
    await office.tickets.assign(ticket_id, (await office.ensure_ai()).id, by="user")
    await office.scheduler.wait_idle(timeout=30)
    first, second = results
    for check in ("ac_coverage", "no_secrets", "log_lint"):
        assert check in first, check
    assert "AC-2" in first and "API key" in first and "print" in first
    assert "Next stage: pr" in second, second
    srun = [r for r in await office.stages.runs(ticket_id) if r.stage == "build"][-1]
    by_id = {c["id"]: c for c in srun.checks}
    assert by_id["coverage_changed_lines"]["status"] == "passed" and "100%" in by_id["coverage_changed_lines"]["summary"]
    assert by_id["review_clean"]["status"] == "skipped" or by_id["review_clean"]["status"] == "passed"


def findings(*items: tuple[str, str], previous: list[dict] | None = None) -> str:
    """A reviewer answer: (severity, claim) pairs on src/app.py, and verdicts on earlier findings."""
    return json.dumps(
        {"findings": [{"severity": s, "file": "src/app.py", "line": 2, "claim": c, "evidence": "AC-2"} for s, c in items], "previous": previous or []},
        ensure_ascii=False,
    )


def reviewer(text: str, prompts: list[str] | None = None):
    async def script(ctx: TurnCtx) -> TurnResult:
        assert "strict, independent code reviewer" in ctx.spec.system_prompt and "def total" in ctx.spec.prompt
        denied = await ctx.gate.before_tool("Bash", {"command": "rm -rf ."}, None)
        assert denied.decision == GateDecision.DENY
        if prompts is not None:
            prompts.append(ctx.spec.prompt)
        return ok(ctx, text)

    return script


async def review_ticket(office: Office, tmp_path: Path) -> int:
    """A ticket at the build stage of a template whose build only checks review_clean, then closes."""
    from mimions.domain.stage import StageDef, StageTemplate
    from mimions.domain.team import TeamSettings

    project = await repo_project(office, tmp_path)
    ticket_id = await build_ticket(office, project)
    stages = [StageDef(id="build", checks=["review_clean"]), StageDef(id="close")]
    team = await office.teams.create_team("T", settings=TeamSettings(stage_templates={"code": StageTemplate(name="code", stages=stages)}))
    await office.db.execute("UPDATE tickets SET team_id = ? WHERE id = ?", (team.id, ticket_id))
    return ticket_id


def change(ctx: TurnCtx) -> None:
    (ctx.spec.cwd / "src" / "app.py").write_text("def total(x, vip=False):\n    return x * 2 if vip else x\n", encoding="utf-8")


async def run_review(office: Office, runtime: FakeRuntime, ticket_id: int, work, *reviewers) -> None:
    runtime.scripts += [work, *reviewers]
    await office.tickets.assign(ticket_id, (await office.ensure_ai()).id, by="user")
    await office.scheduler.wait_idle(timeout=30)


async def review_check(office: Office, ticket_id: int) -> dict:
    srun = [r for r in await office.stages.runs(ticket_id) if r.stage == "build"][-1]
    return next(c for c in srun.checks if c["id"] == "review_clean")


async def stored_review(office: Office, ticket_id: int) -> dict:
    return [r for r in await office.stages.runs(ticket_id) if r.stage == "build"][-1].review


async def reviewer_runs(office: Office) -> int:
    row = await office.db.fetchone("SELECT COUNT(*) AS n FROM runs WHERE purpose = 'reviewer'")
    return int(row["n"])


async def test_reviewer_findings_fail_the_check_until_replied_and_stop_after_two_rounds(office: Office, runtime: FakeRuntime, tmp_path: Path) -> None:
    """Before SI-7 the third call passed by itself after two rounds; now it fails until the AI replies (BR-5)."""
    ticket_id = await review_ticket(office, tmp_path)
    outcomes: list[str] = []
    high = findings(("high", "VIP chưa có test"))

    async def work(ctx: TurnCtx) -> TurnResult:
        change(ctx)
        for _ in range(3):
            outcomes.append(await ctx.office("stage_complete", {"summary": "x"}))
        await ctx.office("review_reply", {"id": "F1", "action": "fixed", "note": "thêm test VIP"})
        await ctx.office("review_reply", {"id": "F2", "action": "wontfix", "note": "trùng F1"})
        outcomes.append(await ctx.office("stage_complete", {"summary": "x"}))
        return ok(ctx)

    await run_review(office, runtime, ticket_id, work, reviewer(high), reviewer(high))
    assert "VIP chưa có test" in outcomes[0] and "review_clean" in outcomes[0]
    assert "review_clean" in outcomes[1] and "F2" in outcomes[1]  # second round still has a high finding
    assert "review_clean" in outcomes[2] and "đã review 2 vòng" in outcomes[2]  # no third round, still failing
    assert "Next stage: close" in outcomes[3]
    statuses = await office.db.fetchall("SELECT status FROM runs WHERE purpose = 'reviewer'")
    assert [r["status"] for r in statuses] == ["succeeded", "succeeded"]


async def test_ac1_ids_are_stable_across_rounds(office: Office, runtime: FakeRuntime, tmp_path: Path) -> None:
    ticket_id = await review_ticket(office, tmp_path)
    seen: list[list[str]] = []

    async def work(ctx: TurnCtx) -> TurnResult:
        change(ctx)
        await ctx.office("stage_complete", {"summary": "x"})
        seen.append([f["id"] for f in (await stored_review(office, ticket_id))["findings"]])
        await ctx.office("stage_complete", {"summary": "x"})
        return ok(ctx)

    first = findings(("high", "a"), ("medium", "b"), ("low", "c"))
    await run_review(office, runtime, ticket_id, work, reviewer(first), reviewer(findings(("low", "d"))))
    assert seen[0] == ["F1", "F2", "F3"]
    stored = {f["id"]: f["claim"] for f in (await stored_review(office, ticket_id))["findings"]}
    assert stored == {"F1": "a", "F2": "b", "F3": "c", "F4": "d"}
    data_ids = {f["id"] for f in (await review_check(office, ticket_id))["data"]["findings"]}
    assert data_ids == {"F1", "F2", "F3", "F4"}


async def test_ac2_unanswered_medium_fails(office: Office, runtime: FakeRuntime, tmp_path: Path) -> None:
    ticket_id = await review_ticket(office, tmp_path)
    outcomes: list[str] = []

    async def work(ctx: TurnCtx) -> TurnResult:
        change(ctx)
        outcomes.append(await ctx.office("stage_complete", {"summary": "x"}))
        return ok(ctx)

    await run_review(office, runtime, ticket_id, work, reviewer(findings(("medium", "thiếu kiểm tra số âm"))))
    check = await review_check(office, ticket_id)
    assert check["status"] == "failed"
    assert "F1" in check["summary"] and "thiếu kiểm tra số âm" in check["summary"]
    assert "cannot finish" in outcomes[0] and "F1 [medium] src/app.py:2 thiếu kiểm tra số âm" in outcomes[0]


async def test_ac3_wontfix_reply_passes_after_rounds(office: Office, runtime: FakeRuntime, tmp_path: Path) -> None:
    ticket_id = await review_ticket(office, tmp_path)
    outcomes: list[str] = []

    async def work(ctx: TurnCtx) -> TurnResult:
        change(ctx)
        outcomes.append(await ctx.office("stage_complete", {"summary": "x"}))
        outcomes.append(await ctx.office("review_reply", {"id": "F1", "action": "wontfix", "note": "ngoài phạm vi, có backlog 02"}))
        outcomes.append(await ctx.office("stage_complete", {"summary": "x"}))
        return ok(ctx)

    await run_review(office, runtime, ticket_id, work, reviewer(findings(("medium", "b"))), reviewer(findings()))
    assert "Reply saved for F1" in outcomes[1]
    assert "Next stage: close" in outcomes[2]
    check = await review_check(office, ticket_id)
    assert check["status"] == "passed"
    assert check["summary"].startswith("0 high · 1 medium (0 đã sửa, 1 không sửa) · 0 low")


async def test_ac4_review_reply_rejects_bad_input(office: Office, runtime: FakeRuntime, tmp_path: Path) -> None:
    from mimions.tools.registry import ToolError

    ticket_id = await review_ticket(office, tmp_path)
    errors: list[str] = []
    before: list[dict] = []

    async def work(ctx: TurnCtx) -> TurnResult:
        change(ctx)
        await ctx.office("stage_complete", {"summary": "x"})
        before.append(await stored_review(office, ticket_id))
        for args in (
            {"id": "F1", "action": "wontfix", "note": "  "},
            {"id": "F9", "action": "fixed", "note": "x"},
            {"id": "F1", "action": "ignore", "note": "x"},
        ):
            with pytest.raises(ToolError) as exc:
                await ctx.office("review_reply", args)
            errors.append(str(exc.value))
        before.append(await stored_review(office, ticket_id))
        await ctx.office("review_reply", {"id": "F1", "action": "fixed", "note": "đã thêm"})
        await ctx.office("review_reply", {"id": "f1", "action": "wontfix", "note": "đổi ý: ngoài phạm vi"})
        return ok(ctx)

    await run_review(office, runtime, ticket_id, work, reviewer(findings(("medium", "b"))))
    assert "reason" in errors[0] and "F9" in errors[1] and "F1" in errors[1] and "fixed, wontfix" in errors[2]
    assert before[0] == before[1]  # nothing saved by the wrong calls
    [f1] = (await stored_review(office, ticket_id))["findings"]
    assert f1["reply"]["action"] == "wontfix" and f1["reply"]["note"] == "đổi ý: ngoài phạm vi"


@pytest.mark.parametrize("verdict", ["still", "resolved"])
async def test_ac5_fixed_is_rechecked(office: Office, runtime: FakeRuntime, tmp_path: Path, verdict: str) -> None:
    ticket_id = await review_ticket(office, tmp_path)
    outcomes: list[str] = []
    prompts: list[str] = []

    async def work(ctx: TurnCtx) -> TurnResult:
        change(ctx)
        await ctx.office("stage_complete", {"summary": "x"})
        await ctx.office("review_reply", {"id": "F1", "action": "fixed", "note": "thêm test"})
        outcomes.append(await ctx.office("stage_complete", {"summary": "x"}))
        return ok(ctx)

    second = findings(previous=[{"id": "F1", "status": verdict, "note": "test vẫn không kiểm VIP"}])
    await run_review(office, runtime, ticket_id, work, reviewer(findings(("medium", "b"))), reviewer(second, prompts))
    assert "F1 [medium] src/app.py:2 b — engineer says fixed: thêm test → RE-CHECK" in prompts[0]
    [f1] = (await stored_review(office, ticket_id))["findings"]
    check = await review_check(office, ticket_id)
    if verdict == "still":
        assert f1["reply"] is None and f1["reopened"] and f1["reviewer_note"] == "test vẫn không kiểm VIP"
        assert check["status"] == "failed" and "mở lại: test vẫn không kiểm VIP" in check["summary"]
    else:
        assert f1["reply"]["action"] == "fixed" and f1["verified"] and not f1["reopened"]
        assert check["status"] == "passed" and "(1 đã sửa, 0 không sửa)" in check["summary"]
        assert "Next stage: close" in outcomes[0]


async def test_ac6_wontfix_not_rechecked(office: Office, runtime: FakeRuntime, tmp_path: Path) -> None:
    ticket_id = await review_ticket(office, tmp_path)
    prompts: list[str] = []

    async def work(ctx: TurnCtx) -> TurnResult:
        change(ctx)
        await ctx.office("stage_complete", {"summary": "x"})
        await ctx.office("review_reply", {"id": "F1", "action": "fixed", "note": "đã sửa"})
        await ctx.office("review_reply", {"id": "F2", "action": "wontfix", "note": "người dùng đã chấp nhận"})
        await ctx.office("stage_complete", {"summary": "x"})
        return ok(ctx)

    second = findings(previous=[{"id": "F1", "status": "resolved"}, {"id": "F2", "status": "still", "note": "vẫn còn"}])
    await run_review(office, runtime, ticket_id, work, reviewer(findings(("medium", "a"), ("medium", "b"))), reviewer(second, prompts))
    assert "F2 [medium] src/app.py:2 b — engineer will not fix: người dùng đã chấp nhận → do not re-check" in prompts[0]
    by_id = {f["id"]: f for f in (await stored_review(office, ticket_id))["findings"]}
    assert by_id["F2"]["reply"]["action"] == "wontfix" and not by_id["F2"]["reopened"] and by_id["F2"]["reviewer_note"] == ""
    assert (await review_check(office, ticket_id))["status"] == "passed"


async def test_ac7_after_max_rounds_no_reviewer_but_still_fails(office: Office, runtime: FakeRuntime, tmp_path: Path) -> None:
    ticket_id = await review_ticket(office, tmp_path)
    outcomes: list[str] = []
    runs_seen: list[int] = []
    checks: list[dict] = []

    async def work(ctx: TurnCtx) -> TurnResult:
        change(ctx)
        await ctx.office("stage_complete", {"summary": "x"})
        for fid in ("F1", "F2", "F3"):
            await ctx.office("review_reply", {"id": fid, "action": "wontfix", "note": "lý do"})
        await ctx.office("stage_complete", {"summary": "x"})  # round 2 adds F4
        outcomes.append(await ctx.office("stage_complete", {"summary": "x"}))
        runs_seen.append(await reviewer_runs(office))
        checks.append(await review_check(office, ticket_id))
        await ctx.office("review_reply", {"id": "F4", "action": "fixed", "note": "đã sửa"})
        outcomes.append(await ctx.office("stage_complete", {"summary": "x"}))
        return ok(ctx)

    first = findings(("medium", "a"), ("medium", "b"), ("high", "c"))
    await run_review(office, runtime, ticket_id, work, reviewer(first), reviewer(findings(("medium", "d"))))
    assert runs_seen == [2] and await reviewer_runs(office) == 2
    assert checks[0]["status"] == "failed" and "F4 [medium] src/app.py:2 d" in checks[0]["summary"]
    assert "F4" in outcomes[0] and "Next stage: close" in outcomes[1]
    check = await review_check(office, ticket_id)
    f4 = next(f for f in check["data"]["findings"] if f["id"] == "F4")
    assert check["status"] == "passed" and f4["unverified"] is True


def state_of(*items: tuple[str, str | None]) -> dict:
    """Stored review state: (severity, reply action or None) per finding."""
    rows = [
        {"id": f"F{i}", "severity": s, "file": "a.py", "line": i, "claim": f"c{i}", "reply": {"action": a, "note": "n"} if a else None, "verified": False, "reopened": False}
        for i, (s, a) in enumerate(items, 1)
    ]
    return {"next": len(rows) + 1, "findings": rows}


def test_ac8_summary_counts_by_severity() -> None:
    from mimions.services.review import evaluate

    state = state_of(("medium", "fixed"), ("medium", "wontfix"), ("low", None), ("low", None), ("low", None))
    result = evaluate(state, rounds=1)
    assert result.status == "passed"
    assert result.summary.startswith("0 high · 2 medium (1 đã sửa, 1 không sửa) · 3 low")
    assert result.data["counts"] == {"high": 0, "medium": 2, "low": 3, "fixed": 1, "wontfix": 1, "open": 0}
    open_one = evaluate(state_of(("high", None), ("medium", "fixed")), rounds=2)
    assert open_one.status == "failed"
    assert open_one.summary.startswith("1 high · 1 medium (1 đã sửa, 0 không sửa, 1 chưa trả lời) · 0 low; đã review 2 vòng")
    assert "- F1 [high] a.py:1 c1" in open_one.summary


def test_ac8_summary_lists_at_most_ten_open_findings() -> None:
    from mimions.services.review import evaluate

    result = evaluate(state_of(*[("medium", None)] * 12), rounds=1)
    assert "- F10 " in result.summary and "- F11 " not in result.summary and "…và 2 điểm nữa" in result.summary


def test_ac9_low_only_passes() -> None:
    from mimions.services.review import evaluate

    result = evaluate(state_of(("low", None), ("low", None)), rounds=1)
    assert result.status == "passed" and result.summary.startswith("0 high · 0 medium (0 đã sửa, 0 không sửa) · 2 low")


def test_ac5_apply_previous_ignores_wontfix_and_unanswered() -> None:
    from mimions.services.review import apply_previous, assign_ids

    state = state_of(("medium", "fixed"), ("medium", "wontfix"), ("medium", None))
    apply_previous(state, [{"id": "f1", "status": "still", "note": "n1"}, {"id": "F2", "status": "still"}, {"id": "F3", "status": "resolved"}, {"id": "F7"}])
    f1, f2, f3 = state["findings"]
    assert f1["reply"] is None and f1["reopened"] and f1["reviewer_note"] == "n1"
    assert f2["reply"]["action"] == "wontfix" and not f2["reopened"]
    assert f3["reply"] is None and not f3["verified"]
    assign_ids(state, [{"severity": "CRITICAL", "claim": "x"}, {"severity": "weird", "claim": "y"}], 2)
    assert [(f["id"], f["severity"]) for f in state["findings"][3:]] == [("F4", "high"), ("F5", "medium")]


async def test_ac10_gate_card_lists_review(office: Office, runtime: FakeRuntime, tmp_path: Path) -> None:
    from mimions.channels.tg_format import card

    ticket_id = await review_ticket(office, tmp_path)
    ticket = await office.tickets.get(ticket_id)
    await office.rules.propose(
        title="Code cần lead", body="", kind="gate", scope=f"team:{ticket.team_id}", spec={"roles": ["lead"], "when": {"paths": ["src/**"]}}, by="user", activate=True
    )
    outcomes: list[str] = []

    async def work(ctx: TurnCtx) -> TurnResult:
        change(ctx)
        await ctx.office("stage_complete", {"summary": "x"})
        await ctx.office("review_reply", {"id": "F1", "action": "wontfix", "note": "ngoài phạm vi"})
        await ctx.office("review_reply", {"id": "F2", "action": "fixed", "note": "đã sửa"})
        outcomes.append(await ctx.office("stage_complete", {"summary": "x"}))
        return ok(ctx)

    first = findings(("high", "thiếu khoá"), ("medium", "thiếu test"), ("low", "tên biến"))
    second = findings(previous=[{"id": "F2", "status": "resolved"}])
    await run_review(office, runtime, ticket_id, work, reviewer(first), reviewer(second))
    assert "gate 'rules'" in outcomes[0]
    [item] = [i for i in await office.interactions.pending(ticket_id=ticket_id) if i.kind.value == "approve_stage"]
    review = item.payload["review"]
    assert [r["id"] for r in review] == ["F1", "F2"]  # low findings are not listed
    assert review[0] == {
        "id": "F1", "severity": "high", "where": "src/app.py:2", "claim": "thiếu khoá", "reply": "không sửa: ngoài phạm vi", "label": "", "reviewer_note": ""
    }
    assert review[1]["reply"] == "đã sửa: đã sửa" and review[1]["label"] == ""  # verified by round 2
    text, _buttons = card(item.model_dump(mode="json"))
    assert "Điểm review" in text and "<b>F1</b> [high] src/app.py:2 thiếu khoá → không sửa: ngoài phạm vi" in text


async def test_review_reply_refused_after_the_stage_finished(office: Office, runtime: FakeRuntime, tmp_path: Path) -> None:
    """The gate card holds a copy of the replies; a finished stage run must not change behind it."""
    from mimions.tools.registry import ToolError

    ticket_id = await review_ticket(office, tmp_path)
    ticket = await office.tickets.get(ticket_id)
    await office.rules.propose(
        title="Code cần lead", body="", kind="gate", scope=f"team:{ticket.team_id}", spec={"roles": ["lead"], "when": {"paths": ["src/**"]}}, by="user", activate=True
    )
    errors: list[str] = []
    before: list[dict] = []

    async def work(ctx: TurnCtx) -> TurnResult:
        change(ctx)
        await ctx.office("stage_complete", {"summary": "x"})
        await ctx.office("review_reply", {"id": "F1", "action": "wontfix", "note": "ngoài phạm vi"})
        await ctx.office("stage_complete", {"summary": "x"})  # passes: the rules gate waits, the ticket stays at build
        before.append(await stored_review(office, ticket_id))
        with pytest.raises(ToolError) as exc:
            await ctx.office("review_reply", {"id": "F1", "action": "fixed", "note": "đổi ý"})
        errors.append(str(exc.value))
        return ok(ctx)

    await run_review(office, runtime, ticket_id, work, reviewer(findings(("medium", "b"))), reviewer(findings()))
    assert "already finished" in errors[0]
    assert await stored_review(office, ticket_id) == before[0]
    [item] = [i for i in await office.interactions.pending(ticket_id=ticket_id) if i.kind.value == "approve_stage"]
    assert item.payload["review"][0]["reply"] == "không sửa: ngoài phạm vi"


def test_gate_card_stays_under_telegram_limit() -> None:
    from mimions.channels.tg_format import LIMIT, card

    checks = [{"id": f"check_{i}", "status": "passed", "summary": "s" * 300} for i in range(11)]
    review = [{"id": f"F{i}", "severity": "medium", "where": "src/a.py:1", "claim": "c" * 300, "reply": "r" * 300, "label": "chưa xác minh"} for i in range(1, 16)]
    payload = {"ticket": "SI-7", "stage_title": "Làm", "title": "t" * 200, "summary": "x " * 1000, "checks": checks, "review": review, "access": ["db"], "min": 2}
    text, _buttons = card({"id": 1, "kind": "approve_stage", "payload": payload})
    assert len(text) <= LIMIT
    assert "<b>F1</b>" in text and "điểm khác (xem trên web)" in text and "check_0" in text
    short, _ = card({"id": 1, "kind": "approve_stage", "payload": {**payload, "summary": "ok", "checks": checks[:2], "review": review[:2]}})
    assert "khác (xem trên web)" not in short and "<b>F2</b>" in short


def test_ac10_gate_items_labels() -> None:
    from mimions.channels.tg_format import review_lines
    from mimions.services.review import evaluate, gate_items

    state = state_of(("medium", "fixed"), ("high", None), ("low", None))
    state["findings"][1].update(reopened=True, reviewer_note="vẫn còn")
    items = gate_items(evaluate(state, rounds=2).data)
    assert [(i["id"], i["label"], i["reply"]) for i in items] == [("F1", "chưa xác minh", "đã sửa: n"), ("F2", "mở lại", "chưa trả lời")]
    assert gate_items(None) == [] and gate_items({}) == []
    many = review_lines([{"id": f"F{i}", "severity": "medium", "where": "a:1", "claim": "x" * 300, "reply": "r"} for i in range(12)])
    assert "+2 điểm khác" in many and "x" * 101 not in many


async def test_ac12_skipped_cases_unchanged(office: Office, runtime: FakeRuntime, tmp_path: Path) -> None:
    ticket_id = await review_ticket(office, tmp_path)
    ticket = await office.tickets.get(ticket_id)
    repo = tmp_path / "svc"

    async def check(workspace: Path) -> CheckResult:
        stage = (await office.stages.template_of(ticket)).stage("build")
        assert stage is not None
        srun = await office.stages.ensure_run(ticket)
        [result] = await office.stages.checks.run(ticket, stage, srun, workspace=workspace, run_id=None, only=["review_clean"])
        return result

    office.settings.ai_review = False
    assert (await check(repo)).model_dump(include={"status", "summary"}) == {"status": "skipped", "summary": "review độc lập đang tắt (ai_review)"}
    office.settings.ai_review = True
    plain = tmp_path / "plain"
    plain.mkdir()
    assert (await check(plain)).summary == "không phải git worktree"
    assert (await check(repo)).summary == "không có thay đổi để review"
    (repo / "src" / "app.py").write_text("def total(x):\n    return x + 1\n", encoding="utf-8")
    runtime.scripts.append(reviewer("không có JSON"))
    result = await check(repo)
    assert result.status == "skipped" and result.summary == "reviewer không trả kết quả có cấu trúc"


async def test_non_json_round_keeps_stored_findings(office: Office, runtime: FakeRuntime, tmp_path: Path) -> None:
    """Plan risk 2 (owner chose it): a round without structured output still fails on stored open findings."""
    ticket_id = await review_ticket(office, tmp_path)

    async def work(ctx: TurnCtx) -> TurnResult:
        change(ctx)
        await ctx.office("stage_complete", {"summary": "x"})
        await ctx.office("stage_complete", {"summary": "x"})
        return ok(ctx)

    await run_review(office, runtime, ticket_id, work, reviewer(findings(("medium", "b"))), reviewer("xin lỗi, không có JSON"))
    check = await review_check(office, ticket_id)
    assert check["status"] == "failed" and "reviewer vòng này không trả kết quả có cấu trúc" in check["summary"] and "F1" in check["summary"]


# ---- SI-34: the reviewer answers through structured output, the JSON text stays the fallback ----------------


def structured_reviewer(answer: dict, seen: list[tuple[str, str]]):
    """A reviewer on a runtime with structured output: the answer comes back in TurnResult.structured, no text."""

    async def script(ctx: TurnCtx) -> TurnResult:
        from mimions.services.review import REVIEW_SCHEMA

        assert ctx.spec.output_schema == REVIEW_SCHEMA
        allowed = await ctx.gate.before_tool("StructuredOutput", answer, "tu1")
        seen.append(("StructuredOutput", allowed.decision.value))
        denied = await ctx.gate.before_tool("Bash", {"command": "ls"}, None)
        seen.append(("Bash", denied.decision.value))
        return TurnResult(status=TurnStatus.COMPLETED, session_id=f"s-{ctx.spec.run_id}", text="", structured=answer)

    return script


async def test_si34_ac1_structured_output_is_read(office: Office, runtime: FakeRuntime, tmp_path: Path) -> None:
    ticket_id = await review_ticket(office, tmp_path)
    seen: list[tuple[str, str]] = []

    async def work(ctx: TurnCtx) -> TurnResult:
        change(ctx)
        await ctx.office("stage_complete", {"summary": "x"})
        return ok(ctx)

    answer = json.loads(findings(("medium", "thiếu kiểm tra số âm"), ("low", "tên biến")))
    await run_review(office, runtime, ticket_id, work, structured_reviewer(answer, seen))
    assert seen == [("StructuredOutput", "allow"), ("Bash", "deny")]  # the answer tool is allowed, nothing else changes
    stored = [(f["id"], f["severity"], f["claim"]) for f in (await stored_review(office, ticket_id))["findings"]]
    assert stored == [("F1", "medium", "thiếu kiểm tra số âm"), ("F2", "low", "tên biến")]
    check = await review_check(office, ticket_id)
    assert check["status"] == "failed" and "reviewer vòng này không trả" not in check["summary"]
    errors = await office.db.fetchall("SELECT status FROM runs WHERE purpose = 'reviewer'")
    assert [r["status"] for r in errors] == ["succeeded"]


async def test_si34_ac1_empty_structured_answer_passes(office: Office, runtime: FakeRuntime, tmp_path: Path) -> None:
    ticket_id = await review_ticket(office, tmp_path)
    outcomes: list[str] = []

    async def work(ctx: TurnCtx) -> TurnResult:
        change(ctx)
        outcomes.append(await ctx.office("stage_complete", {"summary": "x"}))
        return ok(ctx)

    await run_review(office, runtime, ticket_id, work, structured_reviewer({"findings": [], "previous": []}, []))
    check = await review_check(office, ticket_id)
    assert check["status"] == "passed" and check["summary"].startswith("0 high · 0 medium")


async def test_si34_ac2_text_json_without_structured_still_read(office: Office, runtime: FakeRuntime, tmp_path: Path) -> None:
    from mimions.services.review import REVIEWER

    ticket_id = await review_ticket(office, tmp_path)

    async def work(ctx: TurnCtx) -> TurnResult:
        change(ctx)
        await ctx.office("stage_complete", {"summary": "x"})
        return ok(ctx)

    async def kiro_like(ctx: TurnCtx) -> TurnResult:  # no structured output: the JSON object comes as text
        result = await reviewer("Kết quả:\n" + findings(("high", "thiếu khoá")))(ctx)
        assert result.structured is None
        return result

    await run_review(office, runtime, ticket_id, work, kiro_like)
    [f1] = (await stored_review(office, ticket_id))["findings"]
    assert (f1["id"], f1["severity"], f1["claim"]) == ("F1", "high", "thiếu khoá")
    assert "write ONLY the JSON object as your final text" in REVIEWER and "Never call a tool you were not given" in REVIEWER


def test_si34_ac2_structured_without_findings_falls_back_to_text() -> None:
    from mimions.services.review import parse_review, review_data

    assert review_data(None) is None and review_data({"previous": []}) is None and review_data([]) is None
    assert review_data({"findings": [{"claim": "a"}, "x"]}) == {"findings": [{"claim": "a"}], "previous": []}
    assert parse_review(findings(("low", "c"))) == review_data(json.loads(findings(("low", "c"))))


def test_si34_ac3_claude_options_output_format() -> None:
    from claude_agent_sdk import ResultMessage

    from mimions.runtimes.base import TurnSpec
    from mimions.runtimes.claude_sdk import ClaudeSdkRuntime, _to_turn_result
    from mimions.services.review import REVIEW_SCHEMA, _ReadOnlyGate

    runtime = ClaudeSdkRuntime()
    gate = _ReadOnlyGate(Path.cwd())
    spec = TurnSpec(run_id="r1", prompt="p", cwd=Path.cwd(), system_prompt="s", model="m", tools=["Read"], output_schema=REVIEW_SCHEMA)
    assert runtime._options(spec, gate).output_format == {"type": "json_schema", "schema": REVIEW_SCHEMA}
    plain = TurnSpec(run_id="r2", prompt="p", cwd=Path.cwd(), system_prompt="s", model="m", tools=["Read"])
    assert runtime._options(plain, gate).output_format is None

    def result(structured: object) -> ResultMessage:
        return ResultMessage(
            subtype="success", duration_ms=1, duration_api_ms=1, is_error=False, num_turns=1, session_id="s1", result="", structured_output=structured
        )

    answer = {"findings": [], "previous": []}
    assert _to_turn_result(result(answer), [], None, None).structured == answer
    assert _to_turn_result(result(None), ["text"], None, None).structured is None
    assert _to_turn_result(result("not an object"), [], None, None).structured is None


async def test_ac11_last_review_for_the_pr_stage(office: Office, runtime: FakeRuntime, tmp_path: Path) -> None:
    ticket_id = await review_ticket(office, tmp_path)

    async def work(ctx: TurnCtx) -> TurnResult:
        change(ctx)
        await ctx.office("stage_complete", {"summary": "x"})
        await ctx.office("review_reply", {"id": "F1", "action": "wontfix", "note": "lý do"})
        await ctx.office("stage_complete", {"summary": "x"})
        return ok(ctx)

    assert await office.stages.last_review(ticket_id) == []
    await run_review(office, runtime, ticket_id, work, reviewer(findings(("medium", "b"), ("low", "c"))), reviewer(findings()))
    review = await office.stages.last_review(ticket_id)
    assert [(r["id"], r["reply"]) for r in review] == [("F1", "không sửa: lý do")]
    await office.db.execute("UPDATE stage_runs SET outcome = 'rejected' WHERE ticket_id = ? AND stage = 'build'", (ticket_id,))
    assert await office.stages.last_review(ticket_id) == []  # a build sent back is not what the pr stage shows


def test_ac13_build_prompt_and_tool() -> None:
    from mimions.tools.stage_tools import STAGE_TOOLS

    from .test_prompt_pack import _prompt

    for template_name in ("code", "quick"):  # SI-11: the quick workflow's build is reviewed too
        build = _prompt(template_name, office_runs_tests=True).parts["stage"]
        assert "review_reply" in build and "a wontfix needs a reason" in build
    for template_name, stage_id in (("quick", "pr"), ("code", "pr"), ("code", "plan")):
        assert "review_reply" not in _prompt(template_name, office_runs_tests=True, stage_id=stage_id).parts["stage"]
    tool = next(t for t in STAGE_TOOLS if t.name == "review_reply")
    assert tool.input_schema["properties"]["action"]["enum"] == ["fixed", "wontfix"]


async def test_ports_changes_and_artifacts(office: Office, runtime: FakeRuntime, tmp_path: Path) -> None:
    project = await repo_project(office, tmp_path, profile={"ports": ["APP_PORT", "DB_PORT"]})
    ticket = await office.tickets.create("UI", description="x", project_id=project.id)
    env = ticket_env(ticket, project)
    assert env["COMPOSE_PROJECT_NAME"] == f"ao-{ticket.key.lower()}" and int(env["DB_PORT"]) == int(env["APP_PORT"]) + 1
    other = await office.tickets.create("UI 2", description="x", project_id=project.id)
    assert ticket_env(other, project)["APP_PORT"] != env["APP_PORT"]
    await office.db.execute("UPDATE tickets SET stage = 'build', stage_template = 'code' WHERE id = ?", (ticket.id,))
    events: list[dict] = []

    async def work(ctx: TurnCtx) -> TurnResult:
        assert ctx.spec.env["APP_PORT"] == env["APP_PORT"]
        (ctx.spec.cwd / "shot.png").write_bytes(b"\x89PNG fake")
        (ctx.spec.cwd / "src" / "app.py").write_text("def total(x):\n    return x + 0\n", encoding="utf-8")
        out = await ctx.office("artifact_add", {"path": "shot.png", "kind": "screenshot", "caption": "AC-1 màn hình tổng tiền", "ac": "AC-1"})
        assert "Saved screenshot" in out
        return ok(ctx)

    async with office.bus.subscribe() as queue:
        runtime.scripts.append(work)
        await office.tickets.assign(ticket.id, (await office.ensure_ai()).id, by="user")
        await office.scheduler.wait_idle(timeout=30)
        while not queue.empty():
            event = queue.get_nowait()
            if event.kind == "ticket.artifact":
                events.append(event.data)
    assert events and events[0]["kind"] == "screenshot" and Path(events[0]["path"]).is_file()
    root = await office.tickets.root_of(ticket.id)
    diff = await changes(office.settings.workspaces_dir / root.key, "main")
    paths = {f["path"] for f in diff["files"]}
    assert "src/app.py" in paths and diff["branch"].startswith("t/")


def test_coverage_report_parsers(tmp_path: Path) -> None:
    jacoco = '<report><package name="com/acme"><sourcefile name="Refund.java"><line nr="3" ci="2"/><line nr="4" ci="0"/></sourcefile></package></report>'
    assert parse_coverage("jacoco", jacoco, tmp_path) == {"com/acme/Refund.java": {3: True, 4: False}}
    cobertura = (
        '<coverage><packages><package><classes><class filename="src/a.py">'
        '<lines><line number="1" hits="1"/><line number="2" hits="0"/></lines></class></classes></package></packages></coverage>'
    )
    assert parse_coverage("cobertura", cobertura, tmp_path) == {"src/a.py": {1: True, 2: False}}


async def test_artifacts_reach_the_ticket_topic(office: Office, tmp_path: Path) -> None:
    from mimions.channels.telegram import TelegramBridge

    from .test_telegram import FakeBot, tg_message

    bot = FakeBot()
    office.telegram = TelegramBridge(office, bot)
    ready = asyncio.Event()
    task = asyncio.create_task(office.telegram.run(ready))
    await ready.wait()
    try:
        await office.telegram.handle_update(tg_message("/start"))
        ticket = await office.tickets.create("UI", description="x")
        ticket = await office.stages.start(ticket.id, template="code", by="user")
        folder = office.settings.data_dir / "artifacts" / ticket.key
        folder.mkdir(parents=True)
        (folder / "a.png").write_bytes(b"png")
        office.bus.publish("ticket.artifact", ticket_id=ticket.id, path=str(folder / "a.png"), kind="screenshot", caption="AC-1")
        outside = tmp_path / "secret.txt"
        outside.write_text("x", encoding="utf-8")
        office.bus.publish("ticket.artifact", ticket_id=ticket.id, path=str(outside), kind="file", caption="")
        for _ in range(100):
            if bot.documents:
                break
            await asyncio.sleep(0.02)
        await asyncio.sleep(0.1)
        assert [name for _thread, name in bot.documents] == ["a.png"]  # files outside the artifacts folder are never sent
    finally:
        task.cancel()


async def test_watchdog_lets_many_different_edits_through_but_stops_repeats() -> None:
    from types import SimpleNamespace

    from mimions.engine.activity import describe_call
    from mimions.engine.watchdog import Watchdog

    async def event(*_args, **_kwargs) -> None:
        return None

    def edit(old: str, new: str) -> dict:
        activity = describe_call("Edit", {"file_path": "src/a.py", "old_string": old, "new_string": new})
        return {"kind": "edit", "status": "running", "fields": activity.fields}

    office = SimpleNamespace(runs=SimpleNamespace(event=event))
    dog = Watchdog(office, "run_x", stall_after_s=600, slow_command_s=600)
    for i in range(5):  # one change written in several pieces (SI-2, SI-3 were stopped at the third)
        await dog.observe(edit(f"old {i}", f"new {i}"))
    assert dog.loop is None

    await dog.observe(edit("old 1", "new 1"))
    assert dog.loop and "lặp lại" in dog.loop

    reads = Watchdog(office, "run_z", stall_after_s=600, slow_command_s=600)
    for offset in (1, 200, 400, 600, 800):  # reading a big file part by part is not a loop
        activity = describe_call("Read", {"file_path": "src/big.py", "offset": offset, "limit": 200})
        await reads.observe({"kind": "read", "status": "running", "fields": activity.fields})
    assert reads.loop is None


# ---- SI-15: undoing one misplaced edit is not a loop -------------------------------------------------------


def _undo_watchdog(run_id: str):
    from types import SimpleNamespace

    from mimions.engine.activity import describe_call
    from mimions.engine.watchdog import Watchdog

    async def event(*_args, **_kwargs) -> None:
        return None

    def edit(old: str, new: str, path: str = "README.md") -> dict:
        activity = describe_call("Edit", {"file_path": path, "old_string": old, "new_string": new})
        return {"kind": "edit", "status": "running", "fields": activity.fields}

    office = SimpleNamespace(runs=SimpleNamespace(event=event))
    return Watchdog(office, run_id, stall_after_s=600, slow_command_s=600), edit


async def test_ac1_one_undo_of_a_misplaced_edit_does_not_stop() -> None:
    dog, edit = _undo_watchdog("run_ac1")
    await dog.observe(edit("## Usage\n", "## Usage\n### Lint\n"))  # added in the wrong place (SI-14)
    await dog.observe(edit("## Usage\n### Lint\n", "## Usage\n"))  # removed again
    await dog.observe(edit("## End\n", "## End\n### Lint\n"))  # placed where it belongs
    assert dog.loop is None


async def test_ac2_redo_after_undo_or_a_second_undo_stops() -> None:
    redo, edit = _undo_watchdog("run_ac2a")
    await redo.observe(edit("a = 1", "a = 2"))
    await redo.observe(edit("a = 2", "a = 1"))
    assert redo.loop is None
    await redo.observe(edit("a = 1", "a = 2"))  # add, remove, add again
    assert redo.loop and "lặp lại" in redo.loop

    twice, edit = _undo_watchdog("run_ac2b")
    await twice.observe(edit("a = 1", "a = 2"))
    await twice.observe(edit("b = 1", "b = 2"))
    await twice.observe(edit("a = 2", "a = 1"))
    assert twice.loop is None
    await twice.observe(edit("b = 2", "b = 1"))  # second undo in the same file
    assert twice.loop and "hoàn tác 2 lần" in twice.loop


async def test_ac3_a_command_resets_the_undo_count() -> None:
    dog, edit = _undo_watchdog("run_ac3")
    await dog.observe(edit("a = 1", "a = 2"))
    await dog.observe(edit("b = 1", "b = 2"))
    await dog.observe(edit("a = 2", "a = 1"))
    await dog.observe({"kind": "command", "status": "ok", "call_id": "c1", "fields": {"command": "uv run pytest"}})
    await dog.observe(edit("c = 1", "c = 2"))
    await dog.observe(edit("c = 2", "c = 1"))  # one undo since the command
    assert dog.loop is None

    other, edit = _undo_watchdog("run_ac3b")  # undos are counted per file
    await other.observe(edit("a = 1", "a = 2", path="a.py"))
    await other.observe(edit("a = 1", "a = 2", path="b.py"))
    await other.observe(edit("a = 2", "a = 1", path="a.py"))
    await other.observe(edit("a = 2", "a = 1", path="b.py"))
    assert other.loop is None


# ---- SI-26: a long run of different edits of one file is not a loop ---------------------------------------


def _health_watchdog(run_id: str):
    from types import SimpleNamespace

    from mimions.engine.activity import describe_call
    from mimions.engine.watchdog import Watchdog

    events: list[dict] = []

    async def event(_run_id: str, kind: str, payload: dict) -> None:
        if kind == "health":
            events.append(payload)

    def edit(old: str, new: str, path: str = "src/a.py") -> dict:
        activity = describe_call("Edit", {"file_path": path, "old_string": old, "new_string": new})
        return {"kind": "edit", "status": "running", "fields": activity.fields}

    office = SimpleNamespace(runs=SimpleNamespace(event=event))
    return Watchdog(office, run_id, stall_after_s=600, slow_command_s=600), edit, events


async def test_ac1_many_different_edits_of_one_file_only_warn() -> None:
    dog, edit, events = _health_watchdog("run_si26_ac1")
    for i in range(12):  # SI-22: team.js edited 10 times for 6 different parts
        await dog.observe(edit(f"old {i}", f"new {i}"))
    assert dog.loop is None
    assert dog.stop_message() is None
    editing = [e for e in events if e["state"] == "editing"]
    assert len(editing) == 1 and "src/a.py" in editing[0]["title"]
    assert not [e for e in events if e["state"] == "looping"]

    await dog.observe({"kind": "command", "status": "ok", "call_id": "c1", "fields": {"command": "node --check a.js"}})
    for i in range(10):  # after a command the warning may come again
        await dog.observe(edit(f"later {i}", f"new {i}"))
    assert dog.loop is None
    assert len([e for e in events if e["state"] == "editing"]) == 2


async def test_ac1_the_next_edit_of_the_file_is_held_back_once_with_a_reminder() -> None:
    dog, edit, _events = _health_watchdog("run_si26_nudge")
    args = {"file_path": "src/a.py", "old_string": "old 9", "new_string": "new 9"}
    for i in range(9):
        await dog.observe(edit(f"old {i}", f"new {i}"))
    assert dog.nudge_message("Edit", args) is None  # no warning yet
    await dog.observe(edit("old 8b", "new 8b"))  # the tenth edit
    assert dog.nudge_message("Read", {"file_path": "src/a.py"}) is None  # only an edit is held back
    assert dog.nudge_message("Edit", {**args, "file_path": "src/b.py"}) is None  # of that file
    message = dog.nudge_message("Edit", args)
    assert message and "NOT run" in message and "node --check" in message and "src/a.py" in message
    assert dog.nudge_message("Edit", args) is None  # once
    await dog.observe(edit("old 9", "new 9"))  # the held-back call, as the runtime reports it
    await dog.observe(edit("old 9", "new 9"))  # made again after the reminder: not a repeat
    assert dog.loop is None
    await dog.observe(edit("old 9", "new 9"))  # a third time is
    assert dog.loop and "lặp lại" in dog.loop

    reset, edit, _events = _health_watchdog("run_si26_nudge_reset")
    for i in range(10):
        await reset.observe(edit(f"old {i}", f"new {i}"))
    await reset.observe({"kind": "command", "status": "ok", "call_id": "c1", "fields": {"command": "node --check a.js"}})
    assert reset.nudge_message("Edit", {"file_path": "src/a.py", "old_string": "x", "new_string": "y"}) is None  # checked already


async def test_ac1_gate_holds_back_one_edit_after_many_edits(office: Office, runtime: FakeRuntime) -> None:
    ticket = await office.tickets.create("Sửa nhiều", description="x")
    seen: list[tuple[str, str]] = []

    async def many_edits(ctx: TurnCtx) -> TurnResult:
        for i in range(10):
            await ctx.sink("tool_use", {"tool": "Edit", "input": {"file_path": "web/team.js", "old_string": f"a{i}", "new_string": f"b{i}"}, "id": f"e{i}"})
        nxt = {"file_path": "web/team.js", "old_string": "a10", "new_string": "b10"}
        for _ in range(2):
            decision = await ctx.gate.before_tool("Edit", nxt, None)
            seen.append((decision.decision.value, decision.reason))
        return ok(ctx)

    runtime.scripts.append(many_edits)
    await office.stages.start(ticket.id, template="code", by="user")
    await office.scheduler.wait_idle(timeout=20)
    assert seen[0][0] == "deny" and "CHECK FIRST" in seen[0][1] and "ask_human" not in seen[0][1]
    assert seen[1][0] != "deny" or "CHECK FIRST" not in seen[1][1]  # held back once only
    run = (await office.runs.for_ticket(ticket.id))[0]
    health = [a["title"] for a in await office.runs.activities(run.id) if a["kind"] == "health"]
    assert health and "team.js" in health[0] and not [t for t in health if "lặp" in t]


async def test_ac2_a_repeated_edit_in_a_long_run_still_stops() -> None:
    dog, edit, _events = _health_watchdog("run_si26_ac2")
    for i in range(10):
        await dog.observe(edit(f"old {i}", f"new {i}"))
    assert dog.loop is None
    await dog.observe(edit("old 3", "new 3"))
    assert dog.loop and "lặp lại" in dog.loop


async def test_ac3_two_undos_in_a_long_run_still_stop() -> None:
    dog, edit, _events = _health_watchdog("run_si26_ac3")
    for i in range(10):
        await dog.observe(edit(f"old {i}", f"new {i}"))
    assert dog.loop is None
    await dog.observe(edit("new 1", "old 1"))
    assert dog.loop is None
    await dog.observe(edit("new 2", "old 2"))
    assert dog.loop and "hoàn tác 2 lần" in dog.loop


# ---- SI-5: flaky_rerun reuses the build stage's repo:test result -------------------------------------------

FAKE_TEST = """\
import json, pathlib, sys
here = pathlib.Path(__file__).parent
codes = json.loads((here / "codes.json").read_text())
count = here / "count"
n = int(count.read_text()) if count.exists() else 0
count.write_text(str(n + 1))
sys.exit(codes[min(n, len(codes) - 1)])
"""


class FakeTest:
    """A test command outside the repo (the tree stays clean): counts its runs, exits with the codes it is given."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        (folder / "fake_test.py").write_text(FAKE_TEST, encoding="utf-8")

    @property
    def argv(self) -> list[str]:
        return [sys.executable, str(self.folder / "fake_test.py")]

    def will_exit(self, *codes: int) -> None:
        (self.folder / "codes.json").write_text(json.dumps(list(codes)), encoding="utf-8")
        (self.folder / "count").unlink(missing_ok=True)

    @property
    def runs(self) -> int:
        count = self.folder / "count"
        return int(count.read_text()) if count.exists() else 0


@pytest.fixture
def fake_test(tmp_path: Path) -> FakeTest:
    folder = tmp_path / "fake"
    folder.mkdir()
    return FakeTest(folder)


async def run_checks(office: Office, ticket_id: int, workspace: Path, check_id: str) -> tuple[CheckResult, int]:
    ticket = await office.tickets.get(ticket_id)
    stage = (await office.stages.template_of(ticket)).stage(ticket.stage or "")
    assert stage is not None
    srun = await office.stages.ensure_run(ticket)
    [result] = await office.stages.checks.run(ticket, stage, srun, workspace=workspace, run_id=None, only=[check_id])
    return result, srun.id


def without_note(data: dict) -> dict:
    """A check's data without the sentence that says which tests ran (services/test_scope.py words it) and its run time."""
    return {k: v for k, v in data.items() if k not in ("scope_note", "seconds")}


async def finish_build(office: Office, tmp_path: Path, fake_test: FakeTest, *, build_exit: int = 0, dirty: bool = False) -> tuple[int, Path, CheckResult]:
    """A code ticket whose build stage ran repo:test and finished; the ticket is now at the pr stage."""
    project = await repo_project(office, tmp_path, profile={"test": fake_test.argv})
    ticket_id = await build_ticket(office, project)
    repo = Path(project.path)
    if dirty:
        (repo / "notes.txt").write_text("x", encoding="utf-8")
    fake_test.will_exit(build_exit)
    result, srun_id = await run_checks(office, ticket_id, repo, "repo:test")
    if dirty:
        (repo / "notes.txt").unlink()
    await office.db.execute(
        "UPDATE stage_runs SET checks_json = ?, finished_at = ?, outcome = 'completed' WHERE id = ?",
        (json.dumps([result.model_dump()]), "2026-11-01T00:00:00Z", srun_id),
    )
    await office.db.execute("UPDATE tickets SET stage = 'pr' WHERE id = ?", (ticket_id,))
    return ticket_id, repo, result


async def test_ac2_repo_test_records_head_and_clean(office: Office, tmp_path: Path, fake_test: FakeTest) -> None:
    project = await repo_project(office, tmp_path, profile={"test": fake_test.argv})
    ticket_id = await build_ticket(office, project)
    repo = Path(project.path)
    head = git(repo, "rev-parse", "HEAD")
    fake_test.will_exit(0)
    passed, _ = await run_checks(office, ticket_id, repo, "repo:test")
    whole = {"scope": "all", "tests": 0}  # the branch has no change yet: nothing to narrow the suite to
    assert passed.status == "passed" and without_note(passed.data) == {"head": head, "clean": True, **whole}
    # a new commit: on the same commit the office keeps the result it has (AO-25) and would not run the tests again
    git(repo, "commit", "--allow-empty", "-m", "retry")
    head = git(repo, "rev-parse", "HEAD")
    fake_test.will_exit(3)
    failed, _ = await run_checks(office, ticket_id, repo, "repo:test")
    assert failed.status == "failed" and without_note(failed.data) == {"exit": 3, "head": head, "clean": True, **whole}
    (repo / "notes.txt").write_text("x", encoding="utf-8")
    dirty, _ = await run_checks(office, ticket_id, repo, "repo:test")
    assert dirty.data["head"] == head and dirty.data["clean"] is False


async def test_ac3_flaky_rerun_reuses_build_result_when_code_unchanged(office: Office, tmp_path: Path, fake_test: FakeTest) -> None:
    ticket_id, repo, _ = await finish_build(office, tmp_path, fake_test)
    head = git(repo, "rev-parse", "HEAD")
    fake_test.will_exit(0)
    result, _ = await run_checks(office, ticket_id, repo, "flaky_rerun")
    assert fake_test.runs == 1
    assert result.status == "passed"
    assert "bước Làm" in result.summary and head[:7] in result.summary
    assert without_note(result.data) == {"runs": 1, "reused_head": head, "scope": "all", "tests": 0}


async def test_ac4_flaky_rerun_single_run_fails_as_flaky(office: Office, tmp_path: Path, fake_test: FakeTest) -> None:
    ticket_id, repo, _ = await finish_build(office, tmp_path, fake_test)
    fake_test.will_exit(1)
    result, _ = await run_checks(office, ticket_id, repo, "flaky_rerun")
    assert fake_test.runs == 1
    assert result.status == "failed" and "flaky" in result.summary and "exit 0 rồi 1" in result.summary
    assert "bước Làm" in result.summary


async def test_ac4_flaky_rerun_takes_the_exit_of_a_failed_build_result(office: Office, tmp_path: Path, fake_test: FakeTest) -> None:
    ticket_id, repo, build = await finish_build(office, tmp_path, fake_test, build_exit=2)
    assert build.status == "failed"
    fake_test.will_exit(2)
    result, _ = await run_checks(office, ticket_id, repo, "flaky_rerun")
    assert fake_test.runs == 1
    assert result.status == "failed" and "test lỗi cả 2 lần (exit 2)" in result.summary


async def test_ac5_flaky_rerun_runs_twice_when_head_moved(office: Office, tmp_path: Path, fake_test: FakeTest) -> None:
    ticket_id, repo, _ = await finish_build(office, tmp_path, fake_test)
    (repo / "src" / "app.py").write_text("def total(x):\n    return x + 0\n", encoding="utf-8")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-am", "change")
    fake_test.will_exit(0, 1)
    result, _ = await run_checks(office, ticket_id, repo, "flaky_rerun")
    assert fake_test.runs == 2
    assert result.status == "failed"
    assert result.summary == "test cho kết quả khác nhau giữa 2 lần chạy (exit 0 rồi 1): có test flaky"
    assert result.data["runs"] == 2


@pytest.mark.parametrize("when", ["build", "pr"])
async def test_ac6_flaky_rerun_runs_twice_when_tree_dirty(office: Office, tmp_path: Path, fake_test: FakeTest, when: str) -> None:
    ticket_id, repo, build = await finish_build(office, tmp_path, fake_test, dirty=when == "build")
    assert build.data["clean"] is (when != "build")
    if when == "pr":
        (repo / "notes.txt").write_text("x", encoding="utf-8")
    fake_test.will_exit(0)
    result, _ = await run_checks(office, ticket_id, repo, "flaky_rerun")
    assert fake_test.runs == 2
    assert result.status == "passed" and result.summary == "test ổn định qua 2 lần chạy"


@pytest.mark.parametrize(
    ("codes", "status", "summary"),
    [
        ((1, 1), "failed", "test lỗi cả 2 lần (exit 1)"),
        ((0, 1), "failed", "test cho kết quả khác nhau giữa 2 lần chạy (exit 0 rồi 1): có test flaky"),
        ((0, 0), "passed", "test ổn định qua 2 lần chạy"),
    ],
)
@pytest.mark.parametrize("missing", ["no_finished_build", "skipped", "no_head"])
async def test_ac7_flaky_rerun_runs_twice_without_usable_result(
    office: Office, tmp_path: Path, fake_test: FakeTest, missing: str, codes: tuple[int, int], status: str, summary: str
) -> None:
    ticket_id, repo, build = await finish_build(office, tmp_path, fake_test)
    if missing == "no_finished_build":
        await office.db.execute("UPDATE stage_runs SET finished_at = NULL WHERE ticket_id = ? AND stage = 'build'", (ticket_id,))
    else:
        update = {"status": "skipped"} if missing == "skipped" else {"data": {}}  # a result from before SI-5 has no head
        checks = json.dumps([build.model_copy(update=update).model_dump()])
        await office.db.execute("UPDATE stage_runs SET checks_json = ? WHERE ticket_id = ? AND stage = 'build'", (checks, ticket_id))
    fake_test.will_exit(*codes)
    result, _ = await run_checks(office, ticket_id, repo, "flaky_rerun")
    assert fake_test.runs == 2
    assert result.status == status and result.summary == summary


# ---- SI-16: acceptance criteria checked by review ----------------------------------------------------------

REVIEW_REQUIREMENTS = """\
## Acceptance criteria
- AC-1: Given a When b Then c. Ghi chú: chữ [review] ở giữa câu không tính.
- AC-2 [review]: Given tài liệu When đọc Then đúng.
  - Cách kiểm: đọc diff
- AC-3: Given d When e Then f
"""
REVIEW_PLAN = "| AC-1 | test_ac1 |\n| AC-2 | review: đọc diff |\n| AC-3 | test_ac3 |\n"
REVIEW_HANDOFF = "# AC → test\n| AC-1 | test_ac1_x |\n| AC-2 | đọc diff, khớp requirements |\n| AC-3 | test_ac3_x |\n"


async def set_doc(office: Office, ticket_id: int, key: str, body: str) -> None:
    doc = await office.tickets.get_document(ticket_id, key)
    await office.tickets.put_document(ticket_id, key, body, author="Mimions", base_revision=doc.revision if doc else None)


async def review_build(office: Office, tmp_path: Path, requirements: str = REVIEW_REQUIREMENTS, handoff: str = REVIEW_HANDOFF, tests: str = "") -> tuple[int, Path]:
    """A ticket at build on a real git repo: requirements, plan, handoff and an untracked test file with `tests`."""
    project = await repo_project(office, tmp_path)
    ticket_id = await build_ticket(office, project)
    await set_doc(office, ticket_id, "requirements", requirements)
    await set_doc(office, ticket_id, "plan", REVIEW_PLAN)
    await set_doc(office, ticket_id, "handoff", handoff)
    repo = tmp_path / "svc"
    if tests:
        (repo / "tests").mkdir(exist_ok=True)
        (repo / "tests" / "test_app.py").write_text(tests, encoding="utf-8")
    return ticket_id, repo


def test_ac1_review_tag_only_right_after_id() -> None:
    from mimions.services.checks import review_ids

    assert review_ids(REVIEW_REQUIREMENTS) == {"AC-2"}
    assert review_ids("### AC-7 [Review]\nGiven…") == {"AC-7"}
    assert review_ids("- AC-8 nhắc [review] sau chữ\n- AC-9: [review]\n- AC-10 [reviewed]\n") == set()


async def test_ac1_checks_treat_only_the_tagged_ac_as_review(office: Office, tmp_path: Path) -> None:
    ticket_id, repo = await review_build(office, tmp_path, tests="def test_ac3_x():\n    pass\n")
    testable, _ = await run_checks(office, ticket_id, repo, "ac_testable")
    assert testable.status == "passed" and testable.data["review"] == ["AC-2"]
    plan, _ = await run_checks(office, ticket_id, repo, "plan_has_ac_map")
    assert plan.status == "passed" and plan.summary == "plan map đủ 2 AC test, 1 AC review (AC-2)"
    assert plan.data["review"] == ["AC-2"]
    coverage, _ = await run_checks(office, ticket_id, repo, "ac_coverage")
    assert coverage.status == "failed" and coverage.data["missing"] == ["AC-1"]  # the AC naming [review] mid-sentence still needs a test
    assert coverage.data["review"] == ["AC-2"]


async def test_ac2_ac_testable_requires_cach_kiem(office: Office, tmp_path: Path) -> None:
    from mimions.services.checks import how_to_check

    ticket_id, repo = await review_build(office, tmp_path, requirements=REVIEW_REQUIREMENTS.replace("  - Cách kiểm: đọc diff\n", ""))
    result, _ = await run_checks(office, ticket_id, repo, "ac_testable")
    assert result.status == "failed" and "AC-2" in result.summary and "Cách kiểm" in result.summary
    assert result.data["no_how"] == ["AC-2"]
    await set_doc(office, ticket_id, "requirements", REVIEW_REQUIREMENTS)
    result, _ = await run_checks(office, ticket_id, repo, "ac_testable")
    assert result.status == "passed" and result.summary == "3 AC đều kiểm thử được, 1 AC kiểm bằng review (AC-2)"
    assert how_to_check("- **Cách kiểm:** đọc diff\n") == "đọc diff"
    assert how_to_check("cách kiểm: chạy lệnh\n") == "chạy lệnh"
    assert how_to_check("Cách kiểm:\n") is None and how_to_check("Given x") is None
    # An empty line must not borrow the next line (heading or bullet of the next section)
    assert how_to_check("Cách kiểm:\n## Ghi chú\n") is None
    assert how_to_check("- **Cách kiểm:**\n- AC-3: Given a When b Then c\n") is None
    assert how_to_check("Cách kiểm:  \n\n  đọc diff\n") is None


async def test_ac3_review_ac_still_needs_given_when_then(office: Office, tmp_path: Path) -> None:
    requirements = "- AC-1: Given a When b Then c\n- AC-2 [review]: Given tài liệu Then đúng.\n  Cách kiểm: đọc diff\n"
    ticket_id, repo = await review_build(office, tmp_path, requirements=requirements)
    result, _ = await run_checks(office, ticket_id, repo, "ac_testable")
    assert result.status == "failed" and result.summary == "AC chưa ở dạng Given/When/Then: AC-2"


@pytest.mark.parametrize(("tags", "status"), [((1, 2, 3), "failed"), ((1, 2), "passed"), ((1,), "passed")])
async def test_ac4_review_limit_half(office: Office, tmp_path: Path, tags: tuple[int, ...], status: str) -> None:
    lines = [f"- AC-{n}{' [review]' if n in tags else ''}: Given a When b Then c\n  Cách kiểm: đọc\n" for n in range(1, 5)]
    ticket_id, repo = await review_build(office, tmp_path, requirements="".join(lines))
    result, _ = await run_checks(office, ticket_id, repo, "ac_testable")
    assert result.status == status
    if status == "failed":
        assert "quá nhiều AC [review]: 3/4 AC, tối đa 2" in result.summary


async def test_ac4_single_review_ac_fails(office: Office, tmp_path: Path) -> None:
    ticket_id, repo = await review_build(office, tmp_path, requirements="- AC-1 [review]: Given a When b Then c\n  Cách kiểm: đọc\n")
    result, _ = await run_checks(office, ticket_id, repo, "ac_testable")
    assert result.status == "failed" and "1/1 AC, tối đa 0" in result.summary


async def test_ac5_plan_map_includes_review_acs(office: Office, tmp_path: Path) -> None:
    ticket_id, repo = await review_build(office, tmp_path)
    await set_doc(office, ticket_id, "plan", "| AC-1 | test_ac1 |\n| AC-3 | test_ac3 |\n")
    result, _ = await run_checks(office, ticket_id, repo, "plan_has_ac_map")
    assert result.status == "failed" and result.data["missing"] == ["AC-2"]
    await set_doc(office, ticket_id, "plan", REVIEW_PLAN)
    result, _ = await run_checks(office, ticket_id, repo, "plan_has_ac_map")
    assert result.status == "passed" and result.summary == "plan map đủ 2 AC test, 1 AC review (AC-2)"


async def test_ac5_plan_map_summary_without_review_acs(office: Office, tmp_path: Path) -> None:
    ticket_id, repo = await review_build(office, tmp_path, requirements=REQUIREMENTS)
    await set_doc(office, ticket_id, "plan", "AC-1, AC-2")
    result, _ = await run_checks(office, ticket_id, repo, "plan_has_ac_map")
    assert result.status == "passed" and result.summary == "plan map đủ 2 AC test, 0 AC review"


async def test_ac6_ac_coverage_skips_tests_for_review_acs(office: Office, tmp_path: Path) -> None:
    ticket_id, repo = await review_build(office, tmp_path, tests="def test_ac1_x():\n    pass\n\n\ndef test_ac3_x():\n    pass\n")
    result, _ = await run_checks(office, ticket_id, repo, "ac_coverage")
    assert result.status == "passed", result.summary
    assert result.summary == "2/2 AC có test, 1 AC kiểm bằng review: AC-2"


async def test_ac7_ac_coverage_needs_handoff_line(office: Office, tmp_path: Path) -> None:
    from mimions.services.checks import handoff_line

    handoff = "# AC-2 cách kiểm\n| AC-21 | khác |\n| AC-1 | test_ac1_x |\n"  # a heading and AC-21 do not count for AC-2
    ticket_id, repo = await review_build(office, tmp_path, handoff=handoff, tests="def test_ac1_x():\n    pass\n")
    result, _ = await run_checks(office, ticket_id, repo, "ac_coverage")
    assert result.status == "failed"
    assert result.data["no_handoff"] == ["AC-2"] and result.data["missing"] == ["AC-3"]
    assert "chưa có test gắn với: AC-3" in result.summary and "AC [review] chưa có dòng cách kiểm trong handoff: AC-2" in result.summary
    assert handoff_line("| AC-2 | " + "x" * 400, "AC-2") == ("| AC-2 | " + "x" * 400)[:300]


async def test_si29_ac1_ac_coverage_outside_git_still_needs_handoff_line(office: Office, tmp_path: Path) -> None:
    ticket_id, _repo = await review_build(office, tmp_path, handoff="| AC-1 | test_ac1_x |\n")
    plain = tmp_path / "plain"
    plain.mkdir()
    result, _ = await run_checks(office, ticket_id, plain, "ac_coverage")
    assert result.status == "failed", result.summary
    assert result.summary == "AC [review] chưa có dòng cách kiểm trong handoff: AC-2 (thêm dòng có AC id vào bảng AC của handoff)"
    assert result.data["no_handoff"] == ["AC-2"]
    # with the handoff line, only the test part is skipped
    await set_doc(office, ticket_id, "handoff", REVIEW_HANDOFF)
    result, _ = await run_checks(office, ticket_id, plain, "ac_coverage")
    assert result.status == "skipped" and result.summary == "không phải git worktree"


FOUR_PART_HANDOFF = """\
## Thay đổi chính
- Rút gọn hướng dẫn handoff (AC-2 được kiểm ở bảng dưới).

## Cách chạy và kiểm
`uv run pytest tests/test_app.py -n0`

## Bảng AC
| AC | Test / cách kiểm |
|---|---|
| AC-1 | test_ac1_x |
| AC-2 | đọc diff, khớp requirements |
| AC-3 | test_ac3_x; không chụp được: máy không có trình duyệt |

## Giới hạn đã biết
- Không có.
"""


async def test_si35_ac2_four_part_handoff_still_read_by_checks(office: Office, tmp_path: Path) -> None:
    """SI-35: a handoff in the new four-part shape still gives each check its AC line."""
    from mimions.services.checks import handoff_line, review_acs, ui_evidence

    # the first non-heading line naming the AC wins, even outside the table
    assert handoff_line(FOUR_PART_HANDOFF, "AC-2") == "- Rút gọn hướng dẫn handoff (AC-2 được kiểm ở bảng dưới)."
    table_only = FOUR_PART_HANDOFF.replace("(AC-2 được kiểm ở bảng dưới)", "")
    assert handoff_line(table_only, "AC-2") == "| AC-2 | đọc diff, khớp requirements |"
    assert [(a["id"], a["done"]) for a in review_acs(REVIEW_REQUIREMENTS, table_only)] == [("AC-2", "| AC-2 | đọc diff, khớp requirements |")]
    ui_requirements = REVIEW_REQUIREMENTS.replace("- AC-3:", "- AC-3 [ui]:")
    [item] = ui_evidence(ui_requirements, table_only, [])
    assert item["id"] == "AC-3" and item["reasons"] == ["máy không có trình duyệt"]
    ticket_id, repo = await review_build(office, tmp_path, handoff=table_only, tests="def test_ac1_x():\n    pass\n\n\ndef test_ac3_x():\n    pass\n")
    result, _ = await run_checks(office, ticket_id, repo, "ac_coverage")
    assert result.status == "passed", result.summary
    assert result.data["no_handoff"] == [] and result.summary == "2/2 AC có test, 1 AC kiểm bằng review: AC-2"


async def test_ac8_rules_gate_lists_review_acs(office: Office, runtime: FakeRuntime, tmp_path: Path) -> None:
    from mimions.domain.stage import StageDef, StageTemplate
    from mimions.domain.team import TeamSettings

    ticket_id, _repo = await review_build(office, tmp_path)
    stages = [StageDef(id="build", outputs=["handoff"], checks=["outputs"]), StageDef(id="close")]
    team = await office.teams.create_team("T", settings=TeamSettings(stage_templates={"code": StageTemplate(name="code", stages=stages)}))
    await office.db.execute("UPDATE tickets SET team_id = ? WHERE id = ?", (team.id, ticket_id))
    await office.rules.propose(
        title="Code cần lead", body="", kind="gate", scope=f"team:{team.id}", spec={"roles": ["lead"], "when": {"paths": ["src/**"]}}, by="user", activate=True
    )
    outcomes: list[str] = []

    async def work(ctx: TurnCtx) -> TurnResult:
        change(ctx)
        outcomes.append(await ctx.office("stage_complete", {"summary": "x"}))
        return ok(ctx)

    runtime.scripts.append(work)
    await office.tickets.assign(ticket_id, (await office.ensure_ai()).id, by="user")
    await office.scheduler.wait_idle(timeout=30)
    assert "gate 'rules'" in outcomes[0]
    [item] = [i for i in await office.interactions.pending(ticket_id=ticket_id) if i.kind.value == "approve_stage"]
    assert item.payload["review_acs"] == [
        {"id": "AC-2", "title": "AC-2 [review]: Given tài liệu When đọc Then đúng.", "how": "đọc diff", "done": "| AC-2 | đọc diff, khớp requirements |"}
    ]
    await set_doc(office, ticket_id, "handoff", "| AC-1 | test_ac1_x |\n")
    assert [a["done"] for a in await office.stages.review_acs(ticket_id)] == ["chưa ghi cách kiểm"]
    await set_doc(office, ticket_id, "requirements", REQUIREMENTS)
    assert await office.stages.review_acs(ticket_id) == []


def test_ac10_telegram_card_lists_review_acs() -> None:
    from mimions.channels.tg_format import LIMIT, card

    acs = [{"id": "AC-2", "title": "AC-2 [review]: Given tài liệu", "how": "đọc diff", "done": "| AC-2 | đọc diff, khớp |"}]
    checks = [{"id": "outputs", "status": "passed", "summary": "đủ"}]
    payload = {"ticket": "SI-16", "stage_title": "Làm", "title": "t", "summary": "ok", "checks": checks, "review_acs": acs}
    text, _ = card({"id": 1, "kind": "approve_stage", "payload": payload})
    assert "<b>AC kiểm bằng review:</b>" in text and "<b>AC-2</b>" in text and "Cách kiểm: đọc diff" in text and "Đã kiểm: | AC-2 | đọc diff, khớp |" in text
    plain, _ = card({"id": 1, "kind": "approve_stage", "payload": {**payload, "review_acs": []}})
    assert "AC kiểm bằng review" not in plain
    # every block long: the message still fits and each block shows its first item
    checks = [{"id": f"check_{i}", "status": "passed", "summary": "s" * 300} for i in range(11)]
    review = [{"id": f"F{i}", "severity": "medium", "where": "src/a.py:1", "claim": "c" * 300, "reply": "r" * 300, "label": ""} for i in range(1, 16)]
    many = [{"id": f"AC-{i}", "title": "t" * 300, "how": "h" * 300, "done": "d" * 300} for i in range(1, 16)]
    long, _ = card({"id": 1, "kind": "approve_stage", "payload": {**payload, "summary": "x " * 1000, "checks": checks, "review": review, "review_acs": many}})
    assert len(long) <= LIMIT
    assert "check_0" in long and "<b>F1</b>" in long and "<b>AC-1</b>" in long and "AC khác (xem trên web)" in long


SELF2_TICKETS: dict[Path, tuple[int, Path]] = {}


async def self2_testable(office: Office, tmp_path: Path, requirements: str) -> CheckResult:
    """Run ac_testable on `requirements`; a second call in the same test reuses the ticket and swaps the document."""
    if tmp_path in SELF2_TICKETS:
        ticket_id, repo = SELF2_TICKETS[tmp_path]
        await set_doc(office, ticket_id, "requirements", requirements)
    else:
        ticket_id, repo = SELF2_TICKETS[tmp_path] = await review_build(office, tmp_path, requirements=requirements)
    result, _ = await run_checks(office, ticket_id, repo, "ac_testable")
    return result


async def test_self2_ac1_vague_word_fails_and_names_ac_and_term(office: Office, tmp_path: Path) -> None:
    result = await self2_testable(office, tmp_path, "- AC-1: Given trang When mở Then trang hiện nhanh\n")
    assert result.status == "failed" and "AC-1" in result.summary and '"nhanh"' in result.summary
    assert result.summary.startswith("AC có từ mơ hồ, hãy thay bằng số đo hoặc kết quả quan sát được: AC-1")
    assert result.data["vague"] == {"AC-1": ["nhanh"]}


async def test_self2_ac2_quoted_words_are_not_vague(office: Office, tmp_path: Path) -> None:
    from mimions.services.checks import vague_terms

    for quoted in ('"Sửa nhanh"', "“Sửa nhanh”", "`fast`"):
        assert vague_terms(f"Then nút {quoted} bị ẩn") == []
        result = await self2_testable(office, tmp_path, f"- AC-1: Given a When b Then nút {quoted} bị ẩn\n")
        assert result.status == "passed"
    assert vague_terms('Then nút "Sửa nhanh" hiện nhanh') == ["nhanh"]
    assert vague_terms('Then nút "Sửa nhanh hiện') == ["nhanh"]  # an unclosed quote hides nothing


def test_vague_terms_skip_hyphenated_compounds() -> None:
    from mimions.services.checks import vague_terms

    assert vague_terms("Then main is fast-forwarded with a minimal-effort merge") == []
    assert vague_terms("Then giao diện user-friendly và fast") == ["user-friendly", "fast"]


async def test_self2_ac3_clean_ac_keeps_old_summary(office: Office, tmp_path: Path) -> None:
    result = await self2_testable(office, tmp_path, "- AC-1: Given a When b Then danh sách hiện trong vòng 2 giây\n")
    assert result.status == "passed" and result.summary == "1 AC đều kiểm thử được"
    assert "vague" not in result.data


async def test_self2_ac4_summary_lists_both_problems(office: Office, tmp_path: Path) -> None:
    result = await self2_testable(office, tmp_path, "- AC-1: Given a Then hiện v.v.\n")
    assert result.status == "failed"
    assert result.summary == 'AC chưa ở dạng Given/When/Then: AC-1; AC có từ mơ hồ, hãy thay bằng số đo hoặc kết quả quan sát được: AC-1 ("v.v.")'


@pytest.mark.parametrize("text", ["Then hệ thống ghi log vào nhánh chính", "breakfast", "steadfastly", "minimalism", "fetch the page"])
def test_self2_ac5_no_match_inside_longer_words(text: str) -> None:
    from mimions.services.checks import vague_terms

    assert vague_terms(text) == []


def test_self2_ac5_catches_dotted_terms() -> None:
    from mimions.services.checks import vague_terms

    assert vague_terms("Then hiện A, B v.v.") == ["v.v."]
    assert vague_terms("Then hiện A, B etc.") == ["etc."]
    assert vague_terms("Then hiện TODO và ???") == ["todo", "???"]


def test_self2_ac6_case_repeats_and_order() -> None:
    from mimions.services.checks import vague_terms

    assert vague_terms("") == []
    assert vague_terms("Nhanh, FAST và User-Friendly") == ["nhanh", "fast", "user-friendly"]
    assert vague_terms("nhanh nhanh thân thiện nhanh") == ["nhanh", "thân thiện"]


def test_self2_ac7_multiword_across_newline() -> None:
    from mimions.services.checks import vague_terms

    assert vague_terms("Then gửi mail nếu\ncó thể") == ["nếu có thể"]
    assert vague_terms("as far\n  as possible") == ["as far as possible"]


async def test_self2_ac8_only_dirty_ac_named_and_review_ac_counts(office: Office, tmp_path: Path) -> None:
    dirty = "- AC-1: Given a When b Then c\n- AC-2: Given a When b Then hiện thân thiện\n- AC-3: Given a When b Then d\n"
    result = await self2_testable(office, tmp_path, dirty)
    assert result.status == "failed" and result.data["vague"] == {"AC-2": ["thân thiện"]}
    assert "AC-1" not in result.summary and "AC-3" not in result.summary
    review = "- AC-1: Given a When b Then c\n- AC-2 [review]: Given a When b Then c\n  Cách kiểm: đọc, nếu có thể\n"
    result = await self2_testable(office, tmp_path, review)
    assert result.status == "failed" and result.data["vague"] == {"AC-2": ["nếu có thể"]}
    result = await self2_testable(office, tmp_path, "chưa có gì nhanh\n")
    assert result.status == "failed" and "chưa có acceptance criteria" in result.summary


# --- test_design: each AC not tagged [review] needs a valid case and a boundary/error/table/state case ---

DESIGN_REQUIREMENTS = "- AC-1: Given a When b Then c\n- AC-2: Given d When e Then f\n- AC-3 [review]: Given g When h Then i\n  Cách kiểm: đọc\n"
DESIGN_TABLE = (
    "| TC | AC | Loại | Nội dung |\n"
    "| TC-1 | AC-1 | hợp lệ | a |\n| TC-2 | AC-1 | biên | b |\n| TC-3 | AC-2 | hợp lệ | c |\n| TC-4 | AC-2 | lỗi | d |\n"
)


async def designs(office: Office, tmp_path: Path, *plans: str, requirements: str = DESIGN_REQUIREMENTS) -> list[CheckResult]:
    """test_design on one ticket whose plan is replaced by each of `plans` in turn."""
    ticket_id, repo = await review_build(office, tmp_path, requirements=requirements)
    results = []
    for plan in plans:
        await set_doc(office, ticket_id, "plan", plan)
        results.append((await run_checks(office, ticket_id, repo, "test_design"))[0])
    return results


async def design(office: Office, tmp_path: Path, plan: str, requirements: str = DESIGN_REQUIREMENTS) -> CheckResult:
    return (await designs(office, tmp_path, plan, requirements=requirements))[0]


async def test_ac1_test_design_table_passes_with_counts(office: Office, tmp_path: Path) -> None:
    result = await design(office, tmp_path, DESIGN_TABLE)
    assert result.status == "passed" and result.summary == "4 ca kiểm cho 2 AC: 2 hợp lệ, 1 biên, 1 lỗi"
    assert result.data["missing"] == [] and result.data["counts"] == {"hợp lệ": 2, "biên": 1, "lỗi": 1}


async def test_ac1_test_design_extra_columns_and_bold_kind(office: Office, tmp_path: Path) -> None:
    plan = "|TC-1|  AC-1 |  **Hợp lệ** | x | y | z |\n| TC-2 | AC-1 | **Biên** | x |\n| TC-3 | AC-2 | hợp lệ |\n| TC-4 | AC-2 | LỖI |\n"
    result = await design(office, tmp_path, plan)
    assert result.status == "passed" and result.data["counts"] == {"hợp lệ": 2, "biên": 1, "lỗi": 1}


async def test_ac2_test_design_bullets_count_like_the_table(office: Office, tmp_path: Path) -> None:
    plan = "- TC-1 (AC-1) [hợp lệ] a\n- TC-2 (AC-1) [biên] b\n- TC-3 (AC-2) [hợp lệ] c\n- TC-4 (AC-2) [lỗi] d\n"
    table, bullets = await designs(office, tmp_path, DESIGN_TABLE, plan)
    assert bullets.status == "passed" and bullets.summary == table.summary


async def test_ac3_test_design_only_valid_cases_fails_with_fix_hint(office: Office, tmp_path: Path) -> None:
    result = await design(office, tmp_path, DESIGN_TABLE.replace("| TC-4 | AC-2 | lỗi | d |\n", ""))
    assert result.status == "failed" and result.data["missing"] == ["AC-2"]
    assert "AC-2 chỉ có ca hợp lệ (thêm ca biên/lỗi, hoặc ghi 'AC-2: không có ca biên/lỗi: <lý do>')" in result.summary


async def test_ac4_test_design_error_case_without_valid_case_fails(office: Office, tmp_path: Path) -> None:
    result = await design(office, tmp_path, DESIGN_TABLE.replace("| TC-3 | AC-2 | hợp lệ | c |\n", ""))
    assert result.status == "failed" and "AC-2 chưa có ca hợp lệ" in result.summary


async def test_ac5_test_design_ac_without_any_case_fails(office: Office, tmp_path: Path) -> None:
    result = await design(office, tmp_path, "| TC-1 | AC-1 | hợp lệ | a |\n| TC-2 | AC-1 | biên | b |\n")
    assert result.status == "failed" and "AC-2 chưa có ca kiểm nào" in result.summary and result.data["missing"] == ["AC-2"]


async def test_ac6_test_design_exemption_with_reason_passes_and_shows_reason(office: Office, tmp_path: Path) -> None:
    plan = DESIGN_TABLE.replace("| TC-4 | AC-2 | lỗi | d |\n", "") + "- **AC-2: không có ca biên/lỗi: chỉ đổi nhãn nút**\n"
    result = await design(office, tmp_path, plan)
    assert result.status == "passed" and "AC-2" not in result.data["missing"] and "chỉ đổi nhãn nút" in result.summary


async def test_ac7_test_design_empty_reason_or_no_valid_case_is_not_exempt(office: Office, tmp_path: Path) -> None:
    only_valid = DESIGN_TABLE.replace("| TC-4 | AC-2 | lỗi | d |\n", "")
    no_valid = DESIGN_TABLE.replace("| TC-3 | AC-2 | hợp lệ | c |\n", "") + "AC-2: không có ca biên/lỗi: nhãn nút\n"
    for result in await designs(office, tmp_path, only_valid + "AC-2: không có ca biên/lỗi:\n", no_valid):
        assert result.status == "failed" and result.data["missing"] == ["AC-2"]


async def test_ac8_test_design_review_ac_needs_no_case(office: Office, tmp_path: Path) -> None:
    result = await design(office, tmp_path, DESIGN_TABLE)
    assert result.status == "passed" and "AC-3" not in result.data["missing"]


async def test_ac9_test_design_skips_without_numbered_or_testable_ac(office: Office, tmp_path: Path) -> None:
    assert (await design(office, tmp_path, DESIGN_TABLE, requirements="Không có tiêu chí nào\n")).status == "skipped"


async def test_ac9_test_design_skips_when_every_ac_is_review(office: Office, tmp_path: Path) -> None:
    only_review = "- AC-1 [review]: Given a When b Then c\n  Cách kiểm: đọc\n"
    assert (await design(office, tmp_path, "", requirements=only_review)).status == "skipped"


async def test_ac10_test_design_empty_plan_lists_every_ac_in_order(office: Office, tmp_path: Path) -> None:
    result = await design(office, tmp_path, "")
    assert result.status == "failed" and result.data["missing"] == ["AC-1", "AC-2"]


async def test_ac11_test_design_duplicate_id_fails_but_prose_mention_does_not(office: Office, tmp_path: Path) -> None:
    dup, prose = await designs(office, tmp_path, DESIGN_TABLE + "| TC-2 | AC-2 | biên | trùng |\n", DESIGN_TABLE + "Xem thêm TC-2 ở trên.\n")
    assert dup.status == "failed" and dup.data["duplicates"] == ["TC-2"] and "TC-2" in dup.summary
    result = prose
    assert result.status == "passed" and result.data["duplicates"] == []


def test_ac12_test_cases_respects_number_boundaries_and_labels() -> None:
    from mimions.services.checks import test_cases as read_cases

    plan = "| TC-1 | AC-11 | **Biên** | x |\n| TC-10 | AC-1 | LỖI | y |\n"
    assert read_cases(plan) == [{"id": "TC-1", "ac": "AC-11", "kind": "biên"}, {"id": "TC-10", "ac": "AC-1", "kind": "lỗi"}]


async def test_ac13_test_design_unreadable_lines_are_reported_not_counted(office: Office, tmp_path: Path) -> None:
    plan = DESIGN_TABLE.replace("| TC-4 | AC-2 | lỗi | d |\n", "") + "- TC-5 kiểm đơn quá hạn\n| TC-6 | AC-2 | thường | x |\n"
    result = await design(office, tmp_path, plan)
    assert result.status == "failed" and result.data["unmapped"] == ["TC-5"] and result.data["unclassified"] == ["TC-6"]
    assert "TC-5" in result.summary and "TC-6" in result.summary and len(result.data["cases"]) == 3


async def test_ac13_test_design_unknown_ac_is_ignored_and_listed(office: Office, tmp_path: Path) -> None:
    result = await design(office, tmp_path, DESIGN_TABLE + "| TC-9 | AC-9 | lỗi | x |\n")
    assert result.status == "passed" and result.data["unknown_ac"] == ["AC-9"]


def test_ac14_code_plan_stage_has_test_design_and_prompt_names_five_kinds() -> None:
    from mimions.domain.stage import default_templates
    from mimions.engine.prompt_pack import STAGE_INSTRUCTIONS

    code = default_templates()
    assert code["code"].stage("plan").checks == ["outputs", "gate_notes_addressed", "plan_has_ac_map", "test_design", "plan_has_options"]
    assert all("test_design" not in s.checks for s in code["quick"].stages)
    for kind in ("hợp lệ", "biên", "lỗi", "bảng", "trạng thái"):
        assert f"`{kind}`" in STAGE_INSTRUCTIONS["plan"]


async def test_ao77_ac8_review_clean_run_uses_the_reviewer_stage_model(office: Office, runtime: FakeRuntime, tmp_path: Path) -> None:
    office.settings.ai_model = "claude-opus-5-5"
    ticket_id = await review_ticket(office, tmp_path)
    reviewer_models: list[str] = []

    async def work(ctx: TurnCtx) -> TurnResult:
        change(ctx)
        await ctx.office("stage_complete", {"summary": "x"})
        return ok(ctx)

    async def review(ctx: TurnCtx) -> TurnResult:
        reviewer_models.append(ctx.spec.model)
        return ok(ctx, findings())

    await run_review(office, runtime, ticket_id, work, review)

    assert reviewer_models == ["claude-sonnet-5-5"]  # TC-18
