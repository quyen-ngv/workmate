"""AO-9: people waive a failing check of the current stage run (never no_secrets) and force a ticket's status; the AI
only asks through a card. Every waiver and force leaves one comment and one audit row."""

from __future__ import annotations

import argparse
import contextlib
import json
from collections.abc import AsyncIterator
from functools import partial
from typing import Any

import pytest
from fastapi.testclient import TestClient

from minions.app import Office
from minions.cli_team import cmd_stage
from minions.config import Settings
from minions.domain.errors import Conflict, OfficeError
from minions.domain.run import TurnResult, TurnStatus
from minions.domain.stage import StageOutcome
from minions.domain.team import LOCAL_OWNER_ID
from minions.domain.work import InteractionKind, InteractionStatus, TicketStatus
from minions.services.checks import CheckResult
from minions.services.stages import StageError, _apply_waivers
from minions.tools.registry import catalog
from minions.web.server import create_app

from .fakes import FakeRuntime, TurnCtx
from .seed import seed_db
from .test_web import HEADERS, TOKEN, login

REASON = "repo không có code host"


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
def web(tmp_path):
    office = Office(Settings(data_dir=tmp_path / "home"), runtime=FakeRuntime(scripts=[]))
    app = create_app(office, TOKEN)

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        seed_db(office.settings.db_path)
        await office.open()
        yield
        await office.db.close()

    app.router.lifespan_context = lifespan
    with TestClient(app, base_url="http://localhost:8765") as c:
        login(c)
        yield office, c


async def at_pr(office: Office, *, assign: bool = True) -> int:
    """A ticket of the code workflow at its pr stage, no PR linked (pr_linked fails), the AI assigned."""
    ticket = await office.tickets.create("Hoàn tiền", description="x")
    team_id = await office.teams.default_team_id(create=True)
    await office.db.execute("UPDATE tickets SET stage = 'pr', stage_template = 'code', team_id = ? WHERE id = ?", (team_id, ticket.id))
    if assign:
        await office.tickets.assign(ticket.id, (await office.ensure_ai()).id, by="user")
    return ticket.id


async def complete(office: Office, ticket_id: int, waive: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """stage_complete as the AI's run calls it (the checks record their events on that run)."""
    run_id = f"r-test-{ticket_id}"
    await office.db.execute(
        "INSERT OR IGNORE INTO runs(id, actor_id, kind, ticket_id, status, started_at, finished_at) VALUES (?, ?, 'ticket', ?, 'succeeded', ?, ?)",
        (run_id, (await office.ensure_ai()).id, ticket_id, "2026-12-19T00:00:00Z", "2026-12-19T00:01:00Z"),
    )
    return await office.stages.complete(ticket_id, run_id=run_id, summary="PR", workspace=None, waive=waive)


def check(result: dict[str, Any], check_id: str) -> dict[str, Any]:
    return next(c for c in result["checks"] if c["id"] == check_id)


async def current_waivers(office: Office, ticket_id: int) -> list[dict[str, Any]]:
    run = await office.stages.current_run(await office.tickets.get(ticket_id))
    return run.waivers if run else []


async def audits(office: Office, ticket_id: int, action: str) -> list[dict[str, Any]]:
    rows = await office.db.fetchall("SELECT * FROM audit_log WHERE ticket_id = ? AND action = ? ORDER BY id", (ticket_id, action))
    return [{**r, "detail": json.loads(r["detail_json"])} for r in rows]


async def comments_with(office: Office, ticket_id: int, *words: str) -> list[str]:
    return [c.body for c in await office.tickets.comments(ticket_id, limit=500) if all(w in c.body for w in words)]


async def wake_reasons(office: Office, ticket_id: int) -> list[dict[str, Any]]:
    rows = await office.db.fetchall("SELECT payload_json FROM wake_requests WHERE ticket_id = ? ORDER BY id", (ticket_id,))
    return [r for row in rows for r in json.loads(row["payload_json"]).get("reasons", [])]


def run_cli(office: Office, portal: Any, key: str, action: str, *text: str) -> None:
    portal.call(cmd_stage, office, argparse.Namespace(key=key, action=action, text=list(text)))


# ---- AC-1: a person waives a failing check through the API; the next stage_complete counts it as passed ------------


def test_ac1_api_waive_then_complete_passes_marked_waived(web) -> None:
    office, c = web
    ticket_id = c.portal.call(at_pr, office)
    key = c.portal.call(office.tickets.get, ticket_id).key
    assert check(c.portal.call(complete, office, ticket_id), "pr_linked")["status"] == "failed"

    r = c.post(f"/api/tickets/{key}/control", json={"cmd": "waive", "check": "pr_linked", "text": REASON}, headers={**HEADERS, "X-Minions-Name": "Lan"})
    assert r.status_code == 200, r.text

    result = c.portal.call(complete, office, ticket_id)
    assert result["ok"] is True and result.get("external") is True  # no longer blocked: waits for the merge
    pr = check(result, "pr_linked")
    assert pr["status"] == "passed"
    assert pr["data"]["waived"]["by_name"] == "Lan" and pr["data"]["waived"]["reason"] == REASON and pr["data"]["waived"]["at"]
    run = c.portal.call(office.stages.current_run, c.portal.call(office.tickets.get, ticket_id))
    assert check({"checks": run.checks}, "pr_linked")["data"]["waived"]["reason"] == REASON  # saved in checks_json


async def test_ac1_waive_before_any_check_run_and_latest_waiver_wins(office: Office) -> None:
    ticket_id = await at_pr(office)
    await office.stages.waive(ticket_id, "pr_linked", "lý do 1", by="Lan")  # the run has no checks yet
    await office.stages.waive(ticket_id, "pr_linked", "lý do 2", by="Minh")
    assert [(w["check"], w["by_name"], w["reason"]) for w in await current_waivers(office, ticket_id)] == [("pr_linked", "Minh", "lý do 2")]
    assert check(await complete(office, ticket_id), "pr_linked")["data"]["waived"]["reason"] == "lý do 2"


def test_ac1_a_real_pass_is_not_marked_waived() -> None:
    waiver = [{"check": "pr_linked", "by": "Lan", "by_name": "Lan", "reason": "x", "at": "t", "via": "direct"}]
    [passed] = _apply_waivers([CheckResult(id="pr_linked", status="passed", summary="https://pr/1")], waiver)
    assert passed.status == "passed" and "waived" not in passed.data and passed.summary == "https://pr/1"


# ---- AC-2: a reason is required ------------------------------------------------------------------------------------


@pytest.mark.parametrize(("reason", "code"), [("x", 200), ("", 422), ("   \n", 422)])
def test_ac2_blank_reason_is_422_and_nothing_saved(web, reason: str, code: int) -> None:
    office, c = web
    ticket_id = c.portal.call(at_pr, office)
    key = c.portal.call(office.tickets.get, ticket_id).key
    r = c.post(f"/api/tickets/{key}/control", json={"cmd": "waive", "check": "pr_linked", "text": reason}, headers=HEADERS)
    assert r.status_code == code, r.text
    assert len(c.portal.call(current_waivers, office, ticket_id)) == (1 if code == 200 else 0)


# ---- AC-3: a waiver ends with its stage run --------------------------------------------------------------------------


async def test_ac3_waiver_holds_for_the_whole_run(office: Office) -> None:
    ticket_id = await at_pr(office)
    await office.stages.waive(ticket_id, "pr_linked", REASON, by="Lan")
    await office.db.execute("UPDATE tickets SET status = 'in_progress' WHERE id = ?", (ticket_id,))
    for _ in range(2):
        assert check(await complete(office, ticket_id), "pr_linked")["status"] == "passed"


@pytest.mark.parametrize("how", ["retry", "reopen", "other_stage"])
async def test_ac3_waiver_ends_with_its_stage_run(office: Office, how: str) -> None:
    ticket_id = await at_pr(office)
    await office.stages.waive(ticket_id, "pr_linked", REASON, by="Lan")
    if how == "retry":
        await office.stages.retry(ticket_id, by="Lan")
    elif how == "reopen":
        await office.stages.reopen(ticket_id, "build", reason="thiếu test", by="Lan")
        await office.db.execute("UPDATE tickets SET stage = 'pr' WHERE id = ?", (ticket_id,))
        await office.stages._open_run(ticket_id, "pr")  # build done again: a new pr run
    else:
        await office.stages.reopen(ticket_id, "build", reason="thiếu test", by="Lan")
        assert await current_waivers(office, ticket_id) == []  # the build run has none
        return
    assert await current_waivers(office, ticket_id) == []
    assert check(await complete(office, ticket_id), "pr_linked")["status"] == "failed"
    status = await office.stages.status(ticket_id)
    assert status["waivers"] == [] and status["attempt"] == 2


# ---- AC-4: no_secrets is never waived ----------------------------------------------------------------------------------


def test_ac4_no_secrets_never_waived_through_api_and_web(web) -> None:
    office, c = web
    ticket_id = c.portal.call(at_pr, office)
    key = c.portal.call(office.tickets.get, ticket_id).key
    c.portal.call(office.db.execute, "UPDATE tickets SET stage = 'build' WHERE id = ?", (ticket_id,))
    r = c.post(f"/api/tickets/{key}/control", json={"cmd": "waive", "check": "no_secrets", "text": "chỉ là ví dụ"}, headers=HEADERS)
    assert r.status_code == 422 and "no_secrets" in r.text and "không được miễn" in r.text
    ok = c.post(f"/api/tickets/{key}/control", json={"cmd": "waive", "check": "tests_changed", "text": "chỉ sửa CSS"}, headers=HEADERS)
    assert ok.status_code == 200, ok.text  # another check of the same stage is waivable
    assert [w["check"] for w in c.portal.call(current_waivers, office, ticket_id)] == ["tests_changed"]


async def test_ac4_no_secrets_never_waived_through_cli_or_card(office: Office) -> None:
    ticket_id = await at_pr(office)
    key = (await office.tickets.get(ticket_id)).key
    await office.db.execute("UPDATE tickets SET stage = 'build' WHERE id = ?", (ticket_id,))
    with pytest.raises(StageError, match="no_secrets không được miễn"):
        await cmd_stage(office, argparse.Namespace(key=key, action="waive", text=["no_secrets", "ví", "dụ"]))
    await office.db.execute("UPDATE tickets SET stage = 'pr' WHERE id = ?", (ticket_id,))
    result = await complete(office, ticket_id, waive=[{"check": "no_secrets", "reason": "ví dụ"}])
    assert result["waive_refused"] == ["no_secrets: không bao giờ được miễn"] and "waive_requested" not in result
    assert [i for i in await office.interactions.pending(ticket_id=ticket_id) if i.kind == InteractionKind.WAIVE_CHECK] == []


def test_ac4_a_saved_no_secrets_waiver_is_ignored() -> None:
    forged = [{"check": "no_secrets", "by": "Lan", "by_name": "Lan", "reason": "x", "at": "t", "via": "direct"}]
    [result] = _apply_waivers([CheckResult(id="no_secrets", status="failed", summary="1 chỗ giống secret")], forged)
    assert result.status == "failed" and "waived" not in result.data


# ---- AC-5: only a check of the current stage -----------------------------------------------------------------------------


@pytest.mark.parametrize(("check_id", "code"), [("flaky_rerun", 200), ("tests_changed", 422), ("abc", 422)])
def test_ac5_check_not_in_stage_is_422(web, check_id: str, code: int) -> None:
    office, c = web
    ticket_id = c.portal.call(at_pr, office)
    key = c.portal.call(office.tickets.get, ticket_id).key
    r = c.post(f"/api/tickets/{key}/control", json={"cmd": "waive", "check": check_id, "text": "x"}, headers=HEADERS)
    assert r.status_code == code, r.text
    assert len(c.portal.call(current_waivers, office, ticket_id)) == (1 if code == 200 else 0)


# ---- AC-6..8: the AI asks through a card; a person approves or refuses ---------------------------------------------------


async def ask_through_ai(office: Office, runtime: FakeRuntime, ticket_id: int, waive: list[dict[str, str]]) -> str:
    outputs: list[str] = []

    async def ask(ctx: TurnCtx) -> TurnResult:
        outputs.append(await ctx.office("stage_complete", {"summary": "PR", "waive": waive}))
        return TurnResult(status=TurnStatus.COMPLETED, session_id=f"s-{ctx.spec.run_id}")

    runtime.scripts.append(ask)
    await office.scheduler.wait_idle(timeout=20)
    return outputs[0]


async def waive_cards(office: Office, ticket_id: int) -> list[Any]:
    return [i for i in await office.interactions.pending(ticket_id=ticket_id) if i.kind == InteractionKind.WAIVE_CHECK]


async def test_ac6_ai_asks_waiver_opens_card_and_in_review(office: Office, runtime: FakeRuntime) -> None:
    ticket_id = await at_pr(office)
    out = await ask_through_ai(office, runtime, ticket_id, [{"check": "pr_linked", "reason": "không có code host"}])
    assert "waits for a person" in out and "End your turn" in out
    [card] = await waive_cards(office, ticket_id)
    assert card.payload["check"] == "pr_linked" and card.payload["reason"] == "không có code host"
    assert [f["id"] for f in card.payload["failed"]] == ["pr_linked"]
    assert (await office.tickets.get(ticket_id)).status == TicketStatus.IN_REVIEW
    assert (await office.stages.status(ticket_id))["status"] == "needs_you"


async def test_ac6_refused_requests_open_no_card_and_no_second_card(office: Office) -> None:
    ticket_id = await at_pr(office)
    result = await complete(office, ticket_id, waive=[{"check": "flaky_rerun", "reason": "x"}, {"check": "pr_linked", "reason": " "}])
    assert result["waive_refused"] == ["flaky_rerun: không phải check đang fail", "pr_linked: thiếu lý do"]
    assert await waive_cards(office, ticket_id) == []
    for _ in range(2):  # asking again while the card waits opens no second card
        assert (await complete(office, ticket_id, waive=[{"check": "pr_linked", "reason": "x"}]))["waive_requested"] == ["pr_linked"]
    assert len(await waive_cards(office, ticket_id)) == 1


async def test_ac7_approving_card_waives_and_wakes_ai(office: Office) -> None:
    ticket_id = await at_pr(office)
    await complete(office, ticket_id, waive=[{"check": "pr_linked", "reason": "không có code host"}])
    [card] = await waive_cards(office, ticket_id)
    await office.answer(card.id, {"approved": True}, by="Lan")
    [w] = await current_waivers(office, ticket_id)
    assert (w["check"], w["by_name"], w["via"]) == ("pr_linked", "Lan", "card") and "không có code host" in w["reason"]
    assert await comments_with(office, ticket_id, "Lan", "pr_linked", "không có code host")
    assert {"stage": "pr", "waived": "pr_linked"}.items() <= next(r for r in await wake_reasons(office, ticket_id) if "waived" in r).items()
    assert check(await complete(office, ticket_id), "pr_linked")["data"]["waived"]["via"] == "card"


async def test_ac7_card_of_an_older_run_is_cancelled_and_refused(office: Office) -> None:
    ticket_id = await at_pr(office)
    await complete(office, ticket_id, waive=[{"check": "pr_linked", "reason": "x"}])
    [card] = await waive_cards(office, ticket_id)
    await office.stages.retry(ticket_id, by="Lan")
    assert (await office.interactions.get(card.id)).status == InteractionStatus.CANCELLED  # the new run withdrew it
    with pytest.raises(OfficeError):
        await office.answer(card.id, {"approved": True}, by="Lan")
    stale = await office.interactions.create(InteractionKind.WAIVE_CHECK, {**card.payload}, ticket_id=ticket_id)  # same payload, old run
    with pytest.raises(Conflict):
        await office.answer(stale.id, {"approved": True}, by="Lan")
    assert await current_waivers(office, ticket_id) == []


async def test_ac8_rejecting_card_keeps_check_failed(office: Office) -> None:
    ticket_id = await at_pr(office)
    await complete(office, ticket_id, waive=[{"check": "pr_linked", "reason": "x"}])
    [card] = await waive_cards(office, ticket_id)
    await office.answer(card.id, {"approved": False, "note": "có Bitbucket, mở PR đi"}, by="Lan")
    assert await current_waivers(office, ticket_id) == []
    reason = next(r for r in await wake_reasons(office, ticket_id) if "waive_rejected" in r)
    assert reason["waive_rejected"] == "pr_linked" and reason["note"] == "có Bitbucket, mở PR đi"
    assert check(await complete(office, ticket_id), "pr_linked")["status"] == "failed"
    assert [a["outcome"] for a in await audits(office, ticket_id, "stage:waive")] == ["rejected"]
    with pytest.raises(OfficeError):  # answered once already
        await office.answer(card.id, {"approved": True}, by="Minh")


# ---- AC-9: the AI has no tool that waives or forces -------------------------------------------------------------------------


async def test_ac9_ai_tools_cannot_waive_or_force(office: Office) -> None:
    assert [n for n in catalog() if "waive" in n or "force" in n] == []
    assert "no_secrets is never skipped" in catalog()["stage_complete"].description
    ticket_id = await at_pr(office)
    await complete(office, ticket_id, waive=[{"check": "pr_linked", "reason": "x"}])
    assert await current_waivers(office, ticket_id) == []  # asking records nothing until a person approves
    assert check(await complete(office, ticket_id), "pr_linked")["status"] == "failed"


# ---- AC-10: the web command behind the "Miễn" button ---------------------------------------------------------------------------


def test_ac10_web_waive_command(web) -> None:
    office, c = web
    ticket_id = c.portal.call(at_pr, office)
    key = c.portal.call(office.tickets.get, ticket_id).key
    c.portal.call(complete, office, ticket_id)
    r = c.post(f"/api/tickets/{key}/control", json={"cmd": "waive", "check": "pr_linked", "text": REASON}, headers={**HEADERS, "X-Minions-Name": "Lan"})
    assert r.status_code == 200 and r.json()["status"]["waivers"][0]["by_name"] == "Lan"
    c.portal.call(complete, office, ticket_id)
    stage = c.get(f"/api/tickets/{key}/stage").json()
    run = stage["stage_runs"][-1]
    assert check({"checks": run["checks"]}, "pr_linked")["data"]["waived"]["by_name"] == "Lan"
    assert c.post(f"/api/tickets/{key}/control", json={"cmd": "waive", "check": "no_secrets", "text": "x"}, headers=HEADERS).status_code == 422


def test_ac10_team_js_has_the_waive_button() -> None:
    from pathlib import Path

    import minions

    js = (Path(minions.__file__).parent / "web" / "static" / "team" / "team.js").read_text(encoding="utf-8")
    assert 'cmd: "waive"' in js and "no_secrets" in js and 'kind === "waive_check"' in js and 'cmd: "force"' in js


# ---- AC-11: CLI --------------------------------------------------------------------------------------------------------------


async def test_ac11_cli_waive(office: Office, capsys) -> None:
    ticket_id = await at_pr(office)
    key = (await office.tickets.get(ticket_id)).key
    with pytest.raises(StageError, match="lý do"):
        await cmd_stage(office, argparse.Namespace(key=key, action="waive", text=["pr_linked"]))
    assert await current_waivers(office, ticket_id) == []
    await cmd_stage(office, argparse.Namespace(key=key, action="waive", text=["pr_linked", "repo", "không", "có", "code", "host"]))
    [w] = await current_waivers(office, ticket_id)
    assert (w["by"], w["by_name"], w["reason"]) == (LOCAL_OWNER_ID, "Owner", REASON)
    assert "đã miễn check pr_linked" in capsys.readouterr().out


# ---- AC-12: force any status ---------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("start", "to"), [("blocked", "todo"), ("done", "in_progress"), ("backlog", "in_review"), ("cancelled", "todo")])
def test_ac12_force_any_status_ignores_transitions(web, start: str, to: str) -> None:
    office, c = web
    ticket_id = c.portal.call(partial(at_pr, office, assign=False))
    key = c.portal.call(office.tickets.get, ticket_id).key
    c.portal.call(office.db.execute, "UPDATE tickets SET status = ? WHERE id = ?", (start, ticket_id))
    r = c.post(f"/api/tickets/{key}/control", json={"cmd": "force", "status": to, "text": "gỡ kẹt"}, headers=HEADERS)
    assert r.status_code == 200, r.text
    assert c.portal.call(office.tickets.get, ticket_id).status.value == to


@pytest.mark.parametrize(("status", "reason"), [("todo", ""), ("todo", "  "), ("abc", "x")])
def test_ac12_force_needs_reason_and_a_real_status(web, status: str, reason: str) -> None:
    office, c = web
    ticket_id = c.portal.call(partial(at_pr, office, assign=False))
    key = c.portal.call(office.tickets.get, ticket_id).key
    c.portal.call(office.db.execute, "UPDATE tickets SET status = 'blocked' WHERE id = ?", (ticket_id,))
    r = c.post(f"/api/tickets/{key}/control", json={"cmd": "force", "status": status, "text": reason}, headers=HEADERS)
    assert r.status_code == 422
    assert c.portal.call(office.tickets.get, ticket_id).status == TicketStatus.BLOCKED
    assert c.portal.call(audits, office, ticket_id, "ticket:force_status") == []


async def test_ac12_cli_force(office: Office) -> None:
    ticket_id = await at_pr(office, assign=False)
    key = (await office.tickets.get(ticket_id)).key
    with pytest.raises(StageError, match="lý do"):
        await cmd_stage(office, argparse.Namespace(key=key, action="force", text=["in_review"]))
    with pytest.raises(OfficeError, match="trạng thái hợp lệ"):
        await cmd_stage(office, argparse.Namespace(key=key, action="force", text=["abc", "x"]))
    await cmd_stage(office, argparse.Namespace(key=key, action="force", text=["in_review", "x"]))
    assert (await office.tickets.get(ticket_id)).status == TicketStatus.IN_REVIEW


# ---- AC-13: force done skips the stages left and closes the ticket ---------------------------------------------------------------


async def test_ac13_force_done_skips_rest_and_closes(office: Office) -> None:
    ticket_id = await at_pr(office)
    await complete(office, ticket_id)  # opens the pr run
    dependent = await office.tickets.create("Phụ thuộc", description="x")
    await office.tickets.add_blocker(dependent.id, ticket_id)
    question = await office.interactions.create(InteractionKind.QUESTION, {"question": "?"}, ticket_id=ticket_id)
    tool = await office.interactions.create(InteractionKind.APPROVE_TOOL, {"tool": "Bash", "input_hash": "h"}, ticket_id=ticket_id)

    await office.stages.force_status(ticket_id, TicketStatus.DONE, "đã merge tay", by="Lan")

    runs = [(r.stage, r.outcome) for r in await office.stages.runs(ticket_id)]
    assert runs == [("pr", StageOutcome.SKIPPED.value), ("close", StageOutcome.SKIPPED.value)]
    assert all(r.finished_at for r in await office.stages.runs(ticket_id))
    assert (await office.interactions.get(question.id)).status == InteractionStatus.CANCELLED
    assert (await office.interactions.get(tool.id)).status == InteractionStatus.CANCELLED
    assert await office.tickets.open_blockers(dependent.id) == []
    assert (await office.tickets.get(ticket_id)).status == TicketStatus.DONE
    assert (await office.stages.status(ticket_id))["status"] == "done"


@pytest.mark.parametrize("to", [TicketStatus.CANCELLED, TicketStatus.BLOCKED, TicketStatus.DONE])
async def test_ac12_force_stops_the_running_run(office: Office, monkeypatch, to: TicketStatus) -> None:
    ticket_id = await at_pr(office)
    dependent = await office.tickets.create("Phụ thuộc", description="x")
    await office.tickets.add_blocker(dependent.id, ticket_id)
    await office.db.execute(
        "INSERT INTO runs(id, actor_id, kind, ticket_id, status, started_at) VALUES ('r-live', ?, 'ticket', ?, 'running', ?)",
        ((await office.ensure_ai()).id, ticket_id, "2026-12-19T00:00:00Z"),
    )
    await office.db.execute("UPDATE tickets SET status = 'in_progress', checkout_run_id = 'r-live' WHERE id = ?", (ticket_id,))
    stopped: list[str] = []

    async def stop_run(run_id: str) -> None:
        stopped.append(run_id)

    monkeypatch.setattr(office.scheduler, "stop_run", stop_run)
    await office.stages.force_status(ticket_id, to, "khách huỷ yêu cầu", by="Lan")
    assert stopped == ["r-live"] and "r-live" in office.stages.finished_runs
    ticket = await office.tickets.get(ticket_id)
    assert ticket.status == to and ticket.checkout_run_id is None
    assert (await office.tickets.open_blockers(dependent.id) == []) is (to != TicketStatus.BLOCKED)


async def test_ac13_force_done_at_last_stage_and_without_stages(office: Office) -> None:
    ticket_id = await at_pr(office)
    await office.db.execute("UPDATE tickets SET stage = 'close' WHERE id = ?", (ticket_id,))
    await office.stages._open_run(ticket_id, "close")
    await office.stages.force_status(ticket_id, TicketStatus.DONE, "xong", by="Lan")
    assert [(r.stage, r.outcome) for r in await office.stages.runs(ticket_id)] == [("close", "skipped")]

    plain = await office.tickets.create("Không có stage", description="x")
    await office.stages.force_status(plain.id, TicketStatus.DONE, "xong", by="Lan")
    assert (await office.tickets.get(plain.id)).status == TicketStatus.DONE
    assert await office.stages.runs(plain.id) == []


# ---- AC-14: one comment and one audit row per action ---------------------------------------------------------------------------


async def test_ac14_one_comment_and_one_audit_per_action(office: Office) -> None:
    ticket_id = await at_pr(office)
    await office.stages.waive(ticket_id, "pr_linked", REASON, by="Lan")
    assert len(await comments_with(office, ticket_id, "Lan", "pr_linked", REASON)) == 1
    [row] = await audits(office, ticket_id, "stage:waive")
    assert row["outcome"] == "waived" and row["target"].endswith(":pr_linked")
    assert (row["detail"]["by_name"], row["detail"]["reason"]) == ("Lan", REASON)

    await office.db.execute("UPDATE tickets SET status = 'blocked' WHERE id = ?", (ticket_id,))
    await office.stages.force_status(ticket_id, TicketStatus.TODO, "gỡ kẹt", by="Minh")
    assert len(await comments_with(office, ticket_id, "Minh", "blocked → todo", "gỡ kẹt")) == 1
    [row] = await audits(office, ticket_id, "ticket:force_status")
    assert (row["outcome"], row["detail"]["from"], row["detail"]["by_name"], row["detail"]["reason"]) == ("todo", "blocked", "Minh", "gỡ kẹt")


async def test_ac14_refused_action_leaves_no_trace(office: Office) -> None:
    ticket_id = await at_pr(office)
    before = len(await office.tickets.comments(ticket_id, limit=500))
    for bad in (("no_secrets", "x"), ("pr_linked", ""), ("abc", "x")):
        with pytest.raises(StageError):
            await office.stages.waive(ticket_id, *bad, by="Lan")
    with pytest.raises(StageError):
        await office.stages.force_status(ticket_id, TicketStatus.DONE, " ", by="Lan")
    assert len(await office.tickets.comments(ticket_id, limit=500)) == before
    assert await audits(office, ticket_id, "stage:waive") == [] and await audits(office, ticket_id, "ticket:force_status") == []


# ---- AC-15: the stage status lists the waivers ------------------------------------------------------------------------------------


def test_ac15_stage_status_lists_waivers(web, capsys) -> None:
    office, c = web
    ticket_id = c.portal.call(at_pr, office)
    key = c.portal.call(office.tickets.get, ticket_id).key
    c.post(f"/api/tickets/{key}/control", json={"cmd": "waive", "check": "pr_linked", "text": REASON}, headers={**HEADERS, "X-Minions-Name": "Lan"})
    [w] = c.get(f"/api/tickets/{key}/stage").json()["status"]["waivers"]
    assert (w["check"], w["by_name"], w["reason"]) == ("pr_linked", "Lan", REASON) and w["at"]
    run_cli(office, c.portal, key, "status")
    assert f"đã miễn pr_linked bởi Lan lúc {w['at']}: {REASON}" in capsys.readouterr().out

    c.portal.call(partial(office.stages.retry, ticket_id, by="Lan"))
    assert c.get(f"/api/tickets/{key}/stage").json()["status"]["waivers"] == []
