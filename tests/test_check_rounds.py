"""AO-23: failed stage_complete rounds are counted per stage run up to a limit (office setting, a ticket's own, 0 = no
limit); the round that reaches it stops the AI and opens a card for the team ("Cho thêm vòng" / "Tôi tự xử lý").
The ticket's pr stage fails pr_linked while no PR is linked: each stage_complete there is one failed round."""

from __future__ import annotations

import contextlib
import json
import shutil
import subprocess
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import minions
from minions.app import Office
from minions.config import Settings
from minions.domain.errors import Conflict
from minions.domain.run import TurnResult, TurnStatus
from minions.domain.work import Interaction, InteractionKind, InteractionStatus, TicketStatus
from minions.services.stages import StageError
from minions.web.server import create_app

from .fakes import FakeRuntime, TurnCtx
from .seed import seed_db
from .test_web import HEADERS, TOKEN, login

TEAM_JS = Path(minions.__file__).parent / "web" / "static" / "team" / "team.js"
NODE = shutil.which("node")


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


async def at_pr(office: Office, *, limit: int = 3) -> int:
    """A ticket of the code workflow at its pr stage with no PR linked, the AI assigned, the office limit `limit`."""
    office.settings.check_round_limit = limit
    ticket = await office.tickets.create("Hoàn tiền", description="x")
    team_id = await office.teams.default_team_id(create=True)
    await office.db.execute("UPDATE tickets SET stage = 'pr', stage_template = 'code', team_id = ? WHERE id = ?", (team_id, ticket.id))
    await office.tickets.assign(ticket.id, (await office.ensure_ai()).id, by="user")
    return ticket.id


async def fail(office: Office, ticket_id: int, *, summary: str = "Mở PR", waive: list[dict[str, str]] | None = None) -> dict[str, Any]:
    """stage_complete as the AI's run calls it; pr_linked fails."""
    run_id = f"r-test-{ticket_id}"
    await office.db.execute(
        "INSERT OR IGNORE INTO runs(id, actor_id, kind, ticket_id, status, started_at, finished_at) VALUES (?, ?, 'ticket', ?, 'succeeded', ?, ?)",
        (run_id, (await office.ensure_ai()).id, ticket_id, "2026-12-19T00:00:00Z", "2026-12-19T00:01:00Z"),
    )
    return await office.stages.complete(ticket_id, run_id=run_id, summary=summary, workspace=None, waive=waive)


async def fail_times(office: Office, ticket_id: int, times: int) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for n in range(1, times + 1):
        result = await fail(office, ticket_id, summary=f"lần {n}")
    return result


async def rounds(office: Office, ticket_id: int) -> list[dict[str, Any]]:
    run = await office.stages.current_run(await office.tickets.get(ticket_id))
    return run.rounds if run else []


async def round_cards(office: Office, ticket_id: int) -> list[Interaction]:
    return [i for i in await office.interactions.pending(ticket_id=ticket_id) if i.kind == InteractionKind.ROUND_LIMIT]


async def wake_reasons(office: Office, ticket_id: int) -> list[dict[str, Any]]:
    rows = await office.db.fetchall("SELECT payload_json FROM wake_requests WHERE ticket_id = ? ORDER BY id", (ticket_id,))
    return [r for row in rows for r in json.loads(row["payload_json"]).get("reasons", [])]


async def tool_calls(office: Office, runtime: FakeRuntime, calls: int) -> tuple[list[str], list[str]]:
    """The AI's next turn calls stage_complete `calls` times. Returns (tool outputs, the turn's prompt)."""
    outputs: list[str] = []
    prompts: list[str] = []

    async def turn(ctx: TurnCtx) -> TurnResult:
        prompts.append(ctx.spec.prompt)
        for _ in range(calls):
            outputs.append(await ctx.office("stage_complete", {"summary": "Mở PR"}))
        return TurnResult(status=TurnStatus.COMPLETED, session_id=f"s-{ctx.spec.run_id}")

    runtime.scripts.append(turn)
    await office.scheduler.wait_idle(timeout=20)
    return outputs, prompts


def js_source(js: str, name: str) -> str:
    """The source of one top-level function of team.js, `async` included."""
    start = js.index(f"function {name}(")
    if js[start - len("async ") : start] == "async ":
        start -= len("async ")
    return js[start : js.index("\n}\n", start) + 2]


def js_call(names: list[str], expression: str, prelude: str = "") -> Any:
    """Run team.js functions `names` in node with `prelude` stubs; the JSON of `expression`."""
    js = TEAM_JS.read_text(encoding="utf-8")
    sources = [js_source(js, name) for name in names]
    stubs = "const esc = (s) => String(s ?? '');\nconst icon = (n) => '[' + n + ']';\n"  # icons.js (c7f7b23) is not loaded
    program = stubs + prelude + "\n" + "\n".join(sources) + f"\n(async () => console.log(JSON.stringify(await ({expression}))))();\n"
    done = subprocess.run([NODE or "node", "-e", program], capture_output=True, text=True, encoding="utf-8", check=True)
    return json.loads(done.stdout)


needs_node = pytest.mark.skipif(NODE is None, reason="node is not installed")


# ---- AC-1: a failed stage_complete is one round ---------------------------------------------------------------------------


async def test_ac1_first_failed_round_is_recorded_as_1_of_3(office: Office) -> None:
    ticket_id = await at_pr(office, limit=3)

    result = await fail(office, ticket_id, summary="Mở PR lần đầu")

    assert result["round"] == {"n": 1, "limit": 3}
    [entry] = await rounds(office, ticket_id)
    assert (entry["n"], entry["failed"], entry["limit"], entry["summary"]) == (1, ["pr_linked"], 3, "Mở PR lần đầu")


async def test_ac1_tool_says_round_1_of_3(office: Office, runtime: FakeRuntime) -> None:
    await at_pr(office, limit=3)

    outputs, _ = await tool_calls(office, runtime, 1)

    assert "Round 1/3." in outputs[0]
    assert "- pr_linked:" in outputs[0]
    assert outputs[0].endswith("Fix them, then call stage_complete again.")


async def test_ac1_passing_round_adds_no_round(office: Office) -> None:
    ticket_id = await at_pr(office, limit=3)
    await fail(office, ticket_id)
    await office.db.execute("UPDATE tickets SET pr_url = 'https://bitbucket.local/pr/7' WHERE id = ?", (ticket_id,))

    result = await fail(office, ticket_id)

    assert result["ok"] is True
    assert [r["n"] for r in await rounds(office, ticket_id)] == [1]


# ---- AC-2: the round that reaches the limit stops the AI -------------------------------------------------------------------


async def test_ac2_round_at_limit_opens_card_and_ticket_in_review(office: Office) -> None:
    ticket_id = await at_pr(office, limit=3)

    result = await fail_times(office, ticket_id, 3)

    [card] = await round_cards(office, ticket_id)
    assert result["round"] == {"n": 3, "limit": 3, "card": card.id}
    assert (await office.tickets.get(ticket_id)).status == TicketStatus.IN_REVIEW
    assert (await office.stages.status(ticket_id))["status"] == "needs_you"


async def test_ac2_round_below_limit_opens_no_card(office: Office) -> None:
    ticket_id = await at_pr(office, limit=3)

    result = await fail_times(office, ticket_id, 2)

    assert result["round"] == {"n": 2, "limit": 3}
    assert await round_cards(office, ticket_id) == []


async def test_ac2_tool_tells_the_ai_to_end_its_turn(office: Office, runtime: FakeRuntime) -> None:
    await at_pr(office, limit=1)

    outputs, _ = await tool_calls(office, runtime, 1)

    assert "Round 1/1." in outputs[0]
    assert outputs[0].endswith("a person now looks at the failing checks (a card). End your turn now.")


async def test_ac2_open_card_refuses_stage_complete_without_running_checks(office: Office) -> None:
    ticket_id = await at_pr(office, limit=3)
    await fail_times(office, ticket_id, 3)
    checks_before = (await office.stages.current_run(await office.tickets.get(ticket_id))).checks

    with pytest.raises(StageError, match="chờ người"):
        await fail(office, ticket_id)

    run = await office.stages.current_run(await office.tickets.get(ticket_id))
    assert len(run.rounds) == 3
    assert run.checks == checks_before


# ---- AC-3: the card lists every round --------------------------------------------------------------------------------------


async def test_ac3_card_lists_each_round_with_failed_checks_and_summary(office: Office) -> None:
    ticket_id = await at_pr(office, limit=3)

    await fail_times(office, ticket_id, 3)

    [card] = await round_cards(office, ticket_id)
    assert [(r["n"], r["failed"], r["summary"]) for r in card.payload["rounds"]] == [
        (1, ["pr_linked"], "lần 1"), (2, ["pr_linked"], "lần 2"), (3, ["pr_linked"], "lần 3"),
    ]  # fmt: skip
    assert card.payload["limit"] == 3 and card.payload["stage"] == "pr"


async def test_ac3_card_keeps_500_characters_of_a_long_summary(office: Office) -> None:
    ticket_id = await at_pr(office, limit=1)

    await fail(office, ticket_id, summary="Đã thử mở PR. " * 400)

    [card] = await round_cards(office, ticket_id)
    assert len(card.payload["rounds"][0]["summary"]) == 500


@needs_node
def test_ac3_team_js_card_renders_every_round() -> None:
    item = {"id": "ix_1", "kind": "round_limit", "payload": {"limit": 3, "stage_title": "Làm", "rounds": [
        {"n": 1, "limit": 3, "failed": ["repo:test"], "summary": "sửa import"},
        {"n": 2, "limit": 3, "failed": ["repo:test", "repo:lint"], "summary": "sửa assert"},
        {"n": 3, "limit": 3, "failed": ["repo:lint"], "summary": "thêm type hint"},
    ]}}  # fmt: skip

    html = js_call(["card"], f"card({json.dumps(item)}, 'AO-1')", prelude="const cardDraft = () => ({});")  # the typed note (AO-38)

    assert "Vòng 1/3: [x-circle] repo:test" in html and "Vòng 2/3: [x-circle] repo:test, repo:lint" in html and "Vòng 3/3: [x-circle] repo:lint" in html
    assert "AI ghi: thêm type hint" in html
    assert 'data-approve="1"' in html and "Cho thêm vòng" in html and "Tôi tự xử lý" in html


# ---- AC-4: a round asking for a waiver is not counted -------------------------------------------------------------------------


async def test_ac4_round_with_waiver_card_is_not_counted(office: Office) -> None:
    ticket_id = await at_pr(office, limit=3)
    await fail(office, ticket_id)

    result = await fail(office, ticket_id, waive=[{"check": "pr_linked", "reason": "repo không có code host"}])

    assert result["waive_requested"] == ["pr_linked"]
    assert result["round"] == {"n": 1, "limit": 3}
    assert len(await rounds(office, ticket_id)) == 1


@pytest.mark.parametrize("ask", [{"check": "flaky_rerun", "reason": "x"}, {"check": "pr_linked", "reason": " "}])
async def test_ac4_refused_waiver_round_is_counted(office: Office, ask: dict[str, str]) -> None:
    ticket_id = await at_pr(office, limit=3)
    await fail(office, ticket_id)

    result = await fail(office, ticket_id, waive=[ask])

    assert "waive_requested" not in result
    assert len(await rounds(office, ticket_id)) == 2


# ---- AC-5: a person waiving a check starts the rounds again --------------------------------------------------------------------


def test_ac5_waiver_through_the_api_resets_rounds(web) -> None:
    office, c = web
    ticket_id = c.portal.call(at_pr, office)
    key = c.portal.call(office.tickets.get, ticket_id).key
    c.portal.call(fail_times, office, ticket_id, 2)

    r = c.post(f"/api/tickets/{key}/control", json={"cmd": "waive", "check": "pr_linked", "text": "chưa có code host"}, headers=HEADERS)

    assert r.status_code == 200, r.text
    assert c.portal.call(rounds, office, ticket_id) == []


@pytest.mark.parametrize(("approved", "left"), [(True, 0), (False, 1)])
async def test_ac5_waiver_card_resets_rounds_only_when_approved(office: Office, approved: bool, left: int) -> None:
    ticket_id = await at_pr(office, limit=3)
    await fail(office, ticket_id)
    await fail(office, ticket_id, waive=[{"check": "pr_linked", "reason": "repo không có code host"}])
    [card] = [i for i in await office.interactions.pending(ticket_id=ticket_id) if i.kind == InteractionKind.WAIVE_CHECK]

    await office.answer(card.id, {"approved": approved}, by="Lan")

    assert len(await rounds(office, ticket_id)) == left


# ---- AC-6: "Cho thêm vòng" -------------------------------------------------------------------------------------------------------


async def test_ac6_more_rounds_resets_and_wakes_ai_with_the_note(office: Office) -> None:
    ticket_id = await at_pr(office, limit=3)
    await fail_times(office, ticket_id, 3)
    [card] = await round_cards(office, ticket_id)

    await office.answer(card.id, {"approved": True, "note": "PR mở ở Bitbucket nội bộ, dùng pr_link"}, by="Lan")

    assert await rounds(office, ticket_id) == []
    assert (await office.interactions.get(card.id)).status == InteractionStatus.ANSWERED
    reason = next(r for r in await wake_reasons(office, ticket_id) if r.get("more_rounds"))
    assert reason["note"] == "PR mở ở Bitbucket nội bộ, dùng pr_link"


async def test_ac6_ai_reads_the_note_in_its_new_turn(office: Office, runtime: FakeRuntime) -> None:
    ticket_id = await at_pr(office, limit=1)
    await tool_calls(office, runtime, 0)  # the turn the assignment started
    await fail(office, ticket_id)
    [card] = await round_cards(office, ticket_id)

    await office.answer(card.id, {"approved": True, "note": "PR mở ở Bitbucket nội bộ"}, by="Lan")
    _, prompts = await tool_calls(office, runtime, 0)

    assert "A person gave you more rounds to fix the failing checks (the count starts again at 0). Their note: PR mở ở Bitbucket nội bộ" in prompts[0]


async def test_ac6_card_of_an_older_run_is_refused(office: Office) -> None:
    ticket_id = await at_pr(office, limit=1)
    await fail(office, ticket_id)
    [card] = await round_cards(office, ticket_id)
    await office.stages.retry(ticket_id, by="Lan")
    stale = await office.interactions.create(InteractionKind.ROUND_LIMIT, {**card.payload}, ticket_id=ticket_id)

    with pytest.raises(Conflict):
        await office.answer(stale.id, {"approved": True}, by="Lan")

    assert (await office.interactions.get(stale.id)).status == InteractionStatus.CANCELLED


# ---- AC-7: "Tôi tự xử lý" ----------------------------------------------------------------------------------------------------------


async def test_ac7_taking_over_closes_card_without_waking_the_ai(office: Office) -> None:
    ticket_id = await at_pr(office, limit=3)
    await fail_times(office, ticket_id, 3)
    [card] = await round_cards(office, ticket_id)
    wakes_before = await wake_reasons(office, ticket_id)

    await office.answer(card.id, {"approved": False}, by="Lan")

    assert (await office.interactions.get(card.id)).status == InteractionStatus.ANSWERED
    assert (await office.tickets.get(ticket_id)).status == TicketStatus.IN_REVIEW
    assert await wake_reasons(office, ticket_id) == wakes_before


async def test_ac7_retry_after_taking_over_starts_at_round_0(office: Office) -> None:
    ticket_id = await at_pr(office, limit=3)
    await fail_times(office, ticket_id, 3)
    [card] = await round_cards(office, ticket_id)
    await office.answer(card.id, {"approved": False}, by="Lan")

    await office.stages.retry(ticket_id, by="Lan")

    assert await rounds(office, ticket_id) == []
    assert (await fail(office, ticket_id))["round"] == {"n": 1, "limit": 3}


# ---- AC-8: a new stage run starts at round 0 ----------------------------------------------------------------------------------------


async def test_ac8_reopen_starts_a_new_run_at_round_0_and_withdraws_the_card(office: Office) -> None:
    ticket_id = await at_pr(office, limit=2)
    await fail_times(office, ticket_id, 2)
    [card] = await round_cards(office, ticket_id)

    await office.stages.reopen(ticket_id, "pr", reason="thiếu link PR", by="Lan")

    assert await rounds(office, ticket_id) == []
    assert (await office.interactions.get(card.id)).status == InteractionStatus.CANCELLED


async def test_ac8_gate_sent_back_starts_at_round_0(office: Office) -> None:
    ticket_id = await at_pr(office, limit=3)
    await fail_times(office, ticket_id, 2)
    gate = await office.interactions.create(InteractionKind.APPROVE_STAGE, {"stage": "pr", "gate": "review"}, ticket_id=ticket_id)

    await office.answer(gate.id, {"approved": False, "note": "PR thiếu mô tả"}, by="Lan")

    assert await rounds(office, ticket_id) == []
    assert len(await office.stages.runs(ticket_id)) == 2


# ---- AC-9 / AC-10: the limit: the ticket's own, then the office's; 0 = none ---------------------------------------------------------


async def test_ac9_office_limit_5_opens_no_card_at_round_3(office: Office) -> None:
    ticket_id = await at_pr(office, limit=5)

    await fail_times(office, ticket_id, 3)

    assert await round_cards(office, ticket_id) == []


async def test_ac9_office_limit_5_opens_card_at_round_5(office: Office) -> None:
    ticket_id = await at_pr(office, limit=5)

    await fail_times(office, ticket_id, 5)

    [card] = await round_cards(office, ticket_id)
    assert len(card.payload["rounds"]) == 5


@pytest.mark.parametrize(("limit", "card"), [(1, True), (2, False)])
async def test_ac9_first_round_opens_card_only_at_limit_1(office: Office, limit: int, card: bool) -> None:
    ticket_id = await at_pr(office, limit=limit)

    await fail(office, ticket_id)

    assert bool(await round_cards(office, ticket_id)) is card


async def test_ac10_ticket_limit_0_never_opens_a_card(office: Office) -> None:
    ticket_id = await at_pr(office, limit=3)
    await office.tickets.set_check_options(ticket_id, {"round_limit": 0})

    result = await fail_times(office, ticket_id, 4)

    assert result["round"] == {"n": 4, "limit": 0}
    assert await round_cards(office, ticket_id) == []


async def test_ac10_tool_says_no_limit(office: Office, runtime: FakeRuntime) -> None:
    await at_pr(office, limit=0)

    outputs, _ = await tool_calls(office, runtime, 4)

    assert "Round 4 (no limit)." in outputs[3]


@pytest.mark.parametrize(("ticket_limit", "office_limit", "used"), [(5, 3, 5), (None, 3, 3), (None, 7, 7), (0, 3, 0)])
async def test_ac10_limit_order_ticket_then_office(office: Office, ticket_limit: int | None, office_limit: int, used: int) -> None:
    ticket_id = await at_pr(office, limit=office_limit)
    await office.tickets.set_check_options(ticket_id, {} if ticket_limit is None else {"round_limit": ticket_limit})

    assert office.stages.round_limit(await office.tickets.get(ticket_id)) == used


def test_ac10_office_limit_is_3_by_default(tmp_path: Path) -> None:
    assert Settings(data_dir=tmp_path).check_round_limit == 3


@pytest.mark.parametrize("url", ["/api/setup/tests", "/api/tickets/{key}/checks"])
def test_ac10_negative_limit_is_422_and_not_saved(web, url: str) -> None:
    office, c = web
    ticket_id = c.portal.call(at_pr, office)
    key = c.portal.call(office.tickets.get, ticket_id).key

    r = c.post(url.format(key=key), json={"round_limit": -1}, headers=HEADERS)

    assert r.status_code == 422
    assert office.settings.check_round_limit == 3
    assert c.portal.call(office.tickets.get, ticket_id).checks_json is None


def test_ac10_office_limit_is_saved_in_the_config(web, tmp_path: Path) -> None:
    office, c = web

    r = c.post("/api/setup/tests", json={"round_limit": 5}, headers=HEADERS)

    assert r.json()["round_limit"] == 5
    assert "check_round_limit: 5" in (tmp_path / "home" / "config.yaml").read_text(encoding="utf-8")


# ---- AC-13: the checks box says "vòng X/Y" -------------------------------------------------------------------------------------------


@needs_node
@pytest.mark.parametrize(
    ("rounds_json", "text"),
    [
        ([{"n": 1, "limit": 3}, {"n": 2, "limit": 3}], "Kiểm tra (lần 1 · vòng 2/3)"),
        ([{"n": 1, "limit": 0}, {"n": 2, "limit": 0}], "Kiểm tra (lần 1 · vòng 2, không giới hạn)"),
        ([], "Kiểm tra (lần 1)"),
    ],
)
def test_ac13_checks_box_shows_the_round(rounds_json: list[dict[str, int]], text: str) -> None:
    run = {"stage": "pr", "attempt": 1, "finished_at": None, "waivers": [], "rounds": rounds_json,
           "checks": [{"id": "pr_linked", "status": "failed", "summary": "chưa có PR"}]}  # fmt: skip
    prelude = "const state = { bypass: {} }; const UNWAIVABLE = ['no_secrets']; const waiveForm = () => '';"

    html = js_call(["roundText", "checkList"], f"checkList({{ stage: {{ stage_runs: [{json.dumps(run)}] }} }}, {{ stage: 'pr', key: 'AO-1' }})", prelude)

    assert f'<div class="who">{text}</div>' in html


def test_ac13_stage_runs_and_status_carry_the_rounds(web) -> None:
    office, c = web
    ticket_id = c.portal.call(at_pr, office)
    key = c.portal.call(office.tickets.get, ticket_id).key
    c.portal.call(fail_times, office, ticket_id, 2)

    stage = c.get(f"/api/tickets/{key}/stage").json()

    assert [r["n"] for r in stage["stage_runs"][-1]["rounds"]] == [1, 2]
    assert (len(stage["status"]["rounds"]), stage["status"]["round_limit"]) == (2, 3)


# ---- AC-14: a ticket's own limit from the "Kiểm tra" button -------------------------------------------------------------------------


def test_ac14_ticket_limit_5_applies_to_the_next_round(web) -> None:
    office, c = web
    ticket_id = c.portal.call(at_pr, office)
    key = c.portal.call(office.tickets.get, ticket_id).key

    r = c.post(f"/api/tickets/{key}/checks", json={"round_limit": 5}, headers=HEADERS)
    c.portal.call(fail, office, ticket_id)

    assert r.status_code == 200 and r.json()["options"] == {"round_limit": 5}
    assert c.get(f"/api/tickets/{key}/stage").json()["stage_runs"][-1]["rounds"][0]["limit"] == 5


async def test_ac14_raising_the_limit_mid_run_keeps_old_rounds_and_opens_no_card(office: Office) -> None:
    ticket_id = await at_pr(office, limit=3)
    await fail_times(office, ticket_id, 2)
    await office.tickets.set_check_options(ticket_id, {"round_limit": 5})

    await fail(office, ticket_id)

    assert [r["limit"] for r in await rounds(office, ticket_id)] == [3, 3, 5]
    assert await round_cards(office, ticket_id) == []


@needs_node
def test_ac14_ticket_checks_sheet_sends_round_limit() -> None:
    prelude = """
const state = { details: { 'AO-1': { detail: { ticket: { checks_json: '{"round_limit": 5}' } } } } };
const api = async () => ({ tests: { scope: 'changed', round_limit: 3 } });
let shown = '';
const sheet = (title, html) => { shown = html; return { dataset: {} }; };
"""

    html = js_call(["roundLimitText", "pageTicketChecks"], "pageTicketChecks('AO-1').then(() => shown)", prelude)

    assert 'data-tc="round_limit" value="5"' in html
    assert "Theo cài đặt chung (đang 3 vòng)" in html
    assert "round_limit: roundLimit" in TEAM_JS.read_text(encoding="utf-8")
