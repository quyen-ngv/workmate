"""AO-10: the model and effort of a ticket and of each of its stages, changed while the ticket runs."""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from mimions.app import Office
from mimions.config import Settings
from mimions.domain.run import TurnResult, TurnStatus, Usage
from mimions.engine.activity import ActivityTracker
from mimions.services.models import clean_choice, pick_effort, pick_model, with_choice
from mimions.web.server import create_app

from .fakes import FakeRuntime, TurnCtx
from .seed import install_positions, seed_db

OFFICE_MODEL = "claude-sonnet-5-5"  # Settings › AI
OFFICE_EFFORT = "medium"
TOKEN = "t" * 40
HEADERS = {"X-Requested-With": "mimions"}
CODE_STAGES = ["understand", "plan", "build", "pr", "close"]


@pytest.fixture
def runtime() -> FakeRuntime:
    return FakeRuntime(scripts=[])


@pytest.fixture
async def office(tmp_path, runtime) -> AsyncIterator[Office]:
    settings = Settings(data_dir=tmp_path / "home", approval_wait_s=0.05, corrective_turns=0, ai_model=OFFICE_MODEL, ai_effort=OFFICE_EFFORT)
    o = Office(settings, runtime=runtime)
    seed_db(o.settings.db_path)
    await o.open()
    await install_positions(o)
    await o.start_notifier()
    yield o
    await o.close()


@pytest.fixture
async def client(office) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(office, TOKEN)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost:8765", headers=HEADERS) as c:
        await c.get(f"/login?t={TOKEN}")
        yield c


async def start_ticket(office: Office, models: dict | None = None) -> int:
    """A ticket on the code workflow with `models` set before its first run; returns its id once the run is over."""
    ticket = await office.tickets.create("Xuất hoá đơn CSV", description="Thêm nút xuất CSV ở trang hoá đơn")
    if models:
        await office.tickets.set_models(ticket.id, models)
    await office.stages.start(ticket.key, template="code", by="Lan")
    await office.scheduler.wait_idle(timeout=20)
    return ticket.id


async def next_turn(office: Office, ticket_id: int) -> None:
    """Wake the AI on the ticket again (a direction from a person) and wait for that run."""
    await office.stages.steer(ticket_id, "Làm tiếp", by="Lan")
    await office.scheduler.wait_idle(timeout=20)


async def advance(office: Office, ticket_id: int) -> None:
    await office.stages.advance(ticket_id, by="Lan")
    await office.scheduler.wait_idle(timeout=20)


def stored(models_json: str | None) -> dict | None:
    return json.loads(models_json) if models_json else None


# ---- the choice: which model and effort a turn gets (BR-1, BR-2) -------------------------------------------------


@pytest.mark.parametrize(
    ("fallbacks", "expected"),
    [
        (["haiku", OFFICE_MODEL, "opus", "sonnet", "sonnet"], "haiku"),
        ([None, OFFICE_MODEL, "opus", "sonnet", "sonnet"], OFFICE_MODEL),
        ([None, None, "opus", "sonnet", "sonnet"], "opus"),
        ([None, None, None, "haiku", "sonnet"], "haiku"),
        ([None, None, None, None, "sonnet"], "sonnet"),
    ],
)
def test_ac2_ticket_without_model_takes_first_set_level(fallbacks, expected) -> None:
    assert pick_model({}, "plan", fallbacks) == expected


def test_ac4_stage_model_wins_only_on_its_stage() -> None:
    models = {"model": "sonnet", "stages": {"plan": {"model": "opus"}}}
    assert [pick_model(models, stage, ["haiku", OFFICE_MODEL]) for stage in ("plan", "build")] == ["opus", "sonnet"]


def test_ac5_team_model_when_stage_and_ticket_set_nothing() -> None:
    assert pick_model({}, "build", ["haiku", OFFICE_MODEL, "sonnet"]) == "haiku"


def test_ac5_office_model_when_team_sets_nothing() -> None:
    assert pick_model({}, "build", [None, OFFICE_MODEL, "sonnet"]) == OFFICE_MODEL


def test_ac6_ticket_model_without_effort_takes_office_effort() -> None:
    assert pick_effort({"model": "opus"}, "build", "medium") == "medium"


@pytest.mark.parametrize(
    ("models", "expected"),
    [
        ({"model": "sonnet", "effort": "low", "stages": {"plan": {"model": "opus", "effort": "max"}}}, "max"),
        ({"model": "sonnet", "effort": "low", "stages": {"plan": {"model": "opus"}}}, "low"),
        ({"stages": {"plan": {"model": "opus"}}}, "medium"),
    ],
)
def test_ac6_effort_of_stage_then_ticket_then_office(models, expected) -> None:
    assert pick_effort(models, "plan", "medium") == expected


def test_ac7_unknown_effort_is_refused() -> None:
    with pytest.raises(ValueError, match=r"^Effort: low, medium, high, xhigh, max$"):
        clean_choice("opus", "turbo")


@pytest.mark.parametrize(("effort", "expected"), [("max", {"model": "opus", "effort": "max"}), ("", {"model": "opus"})])
def test_ac7_last_effort_and_empty_effort_are_accepted(effort, expected) -> None:
    assert clean_choice("opus", effort) == expected


def test_ac7_effort_without_model_asks_for_a_model() -> None:
    with pytest.raises(ValueError, match="^Chọn model$"):
        clean_choice("   ", "high")


def test_ac4_stage_outside_the_workflow_is_refused() -> None:
    with pytest.raises(ValueError, match="^Không có bước 'deploy'"):
        with_choice({}, "deploy", {"model": "opus"}, CODE_STAGES)


# ---- what the runs get --------------------------------------------------------------------------------------------


async def test_ac2_ticket_without_model_runs_like_today(office, runtime) -> None:
    await start_ticket(office)
    assert (runtime.specs[0].model, runtime.specs[0].effort) == (OFFICE_MODEL, OFFICE_EFFORT)


async def test_ac4_plan_runs_stage_model_and_build_runs_ticket_model(office, runtime) -> None:
    ticket_id = await start_ticket(office, {"model": "sonnet", "stages": {"plan": {"model": "opus"}}})
    understand = len(runtime.specs)
    await advance(office, ticket_id)
    plan = len(runtime.specs)
    await advance(office, ticket_id)
    by_stage = {"plan": {s.model for s in runtime.specs[understand:plan]}, "build": {s.model for s in runtime.specs[plan:]}}
    assert by_stage == {"plan": {"opus"}, "build": {"sonnet"}}


async def test_ac8_change_during_a_turn_applies_from_the_next_run(office, runtime) -> None:
    ticket_id = await start_ticket(office, {"model": "sonnet"})

    async def changed_meanwhile(ctx: TurnCtx) -> None:
        await office.tickets.set_models(ticket_id, {"model": "opus"})

    runtime.scripts.append(changed_meanwhile)
    await next_turn(office, ticket_id)
    changed_run = runtime.specs[-1]
    await next_turn(office, ticket_id)
    run = await office.runs.get(changed_run.run_id)
    assert (changed_run.model, run.status.value, runtime.specs[-1].model) == ("sonnet", "succeeded", "opus")


async def test_ac8_corrective_turn_keeps_the_model_of_its_run(office, runtime) -> None:
    ticket_id = await start_ticket(office, {"model": "sonnet"})
    office.settings.corrective_turns = 1
    models_seen: list[str] = []

    async def changed_meanwhile(ctx: TurnCtx) -> None:
        await office.tickets.set_models(ticket_id, {"model": "opus"})

    async def corrective(ctx: TurnCtx) -> None:
        models_seen.append(ctx.spec.model)

    runtime.scripts += [changed_meanwhile, corrective]
    await next_turn(office, ticket_id)
    assert models_seen == ["sonnet"]


async def test_ac9_same_runtime_resumes_the_stage_session_with_the_new_model(office, runtime) -> None:
    ticket_id = await start_ticket(office, {"model": "sonnet"})
    before = runtime.specs[-1]
    await office.tickets.set_models(ticket_id, {"model": "opus"})
    await next_turn(office, ticket_id)
    assert (runtime.specs[-1].model, runtime.specs[-1].resume_session_id) == ("opus", f"sess-{before.run_id}")


async def test_ac9_retried_stage_starts_a_new_session_whatever_the_model(office, runtime) -> None:
    ticket_id = await start_ticket(office, {"model": "sonnet"})
    await office.tickets.set_models(ticket_id, {"model": "opus"})
    await office.stages.retry(ticket_id, by="Lan")
    await office.scheduler.wait_idle(timeout=20)
    assert (runtime.specs[-1].model, runtime.specs[-1].resume_session_id) == ("opus", None)


async def test_ac10_other_runtime_never_gets_the_claude_session(office, runtime) -> None:
    ticket_id = await start_ticket(office, {"model": "sonnet"})
    await office.tickets.set_models(ticket_id, {"model": "kiro:claude-sonnet-4.6"})
    await next_turn(office, ticket_id)
    assert (runtime.specs[-1].model, runtime.specs[-1].resume_session_id) == ("kiro:claude-sonnet-4.6", None)


async def test_ac10_other_runtime_starts_from_the_first_prompt_of_the_stage(office, runtime) -> None:
    ticket_id = await start_ticket(office, {"model": "sonnet"})
    await office.tickets.set_models(ticket_id, {"model": "kiro:claude-sonnet-4.6"})
    await next_turn(office, ticket_id)
    assert "You start stage understand of" in runtime.specs[-1].prompt


# ---- the timeline -------------------------------------------------------------------------------------------------


def turn_title(payload: dict) -> str:
    activity = ActivityTracker().classify("run-1", "turn", payload)
    assert activity is not None
    return activity.title


def test_ac11_turn_line_shows_model_and_effort() -> None:
    payload = {"status": "completed", "usage": {"input_tokens": 900, "output_tokens": 100, "model": "opus"}, "effort": "high"}
    assert turn_title(payload).endswith("· opus · high")


def test_ac11_turn_line_of_an_old_run_has_only_the_model() -> None:
    payload = {"status": "completed", "usage": {"input_tokens": 900, "output_tokens": 100, "model": "opus"}}
    assert turn_title(payload).endswith("1.0k tok · opus")


async def test_ac11_turn_event_keeps_requested_model_and_effort_when_runtime_is_silent(office, runtime) -> None:
    async def silent(ctx: TurnCtx) -> TurnResult:
        return TurnResult(status=TurnStatus.COMPLETED, session_id="s", usage=Usage(input_tokens=10, output_tokens=5))

    runtime.scripts.append(silent)
    await start_ticket(office, {"model": "opus", "effort": "high"})
    turn = next(e for e in await office.runs.events(runtime.specs[0].run_id) if e["kind"] == "turn")
    assert (turn["payload"]["usage"]["model"], turn["payload"]["effort"]) == ("opus", "high")


# ---- the API --------------------------------------------------------------------------------------------------------


async def test_ac1_new_task_with_model_and_effort_runs_with_them(office, runtime, client) -> None:
    response = await client.post("/api/tasks", json={"title": "Xuất hoá đơn CSV", "template": "code", "model": "opus", "effort": "high"})
    await office.scheduler.wait_idle(timeout=20)
    ticket = await office.tickets.get(response.json()["key"])
    assert (stored(ticket.models_json), runtime.specs[0].model, runtime.specs[0].effort) == ({"model": "opus", "effort": "high"}, "opus", "high")


async def test_ac1_new_task_with_empty_model_sets_nothing(office, client) -> None:
    response = await client.post("/api/tasks", json={"title": "Xuất hoá đơn CSV", "template": "code", "model": "", "effort": ""})
    assert response.json()["models_json"] is None


async def test_ac3_change_on_ticket_page_shows_and_runs_new_model(office, runtime, client) -> None:
    ticket_id = await start_ticket(office, {"model": "sonnet"})
    ticket = await office.tickets.get(ticket_id)
    response = await client.post(f"/api/tickets/{ticket.key}/models", json={"model": "opus"})
    await next_turn(office, ticket_id)
    assert (stored(response.json()["models_json"]), runtime.specs[-1].model) == ({"model": "opus"}, "opus")


async def test_ac3_empty_model_clears_the_ticket_choice(office, runtime, client) -> None:
    ticket_id = await start_ticket(office, {"model": "opus"})
    ticket = await office.tickets.get(ticket_id)
    response = await client.post(f"/api/tickets/{ticket.key}/models", json={"model": ""})
    await next_turn(office, ticket_id)
    assert (response.json()["models_json"], runtime.specs[-1].model) == (None, OFFICE_MODEL)


async def test_ac4_stage_choice_through_api_keeps_ticket_choice(office, client) -> None:
    ticket_id = await start_ticket(office, {"model": "sonnet"})
    ticket = await office.tickets.get(ticket_id)
    response = await client.post(f"/api/tickets/{ticket.key}/models", json={"stage": "plan", "model": "opus", "effort": "high"})
    assert stored(response.json()["models_json"]) == {"model": "sonnet", "stages": {"plan": {"model": "opus", "effort": "high"}}}


async def test_ac4_stage_outside_workflow_through_api_is_422_and_saves_nothing(office, client) -> None:
    ticket_id = await start_ticket(office, {"model": "sonnet"})
    ticket = await office.tickets.get(ticket_id)
    response = await client.post(f"/api/tickets/{ticket.key}/models", json={"stage": "deploy", "model": "opus"})
    after = await office.tickets.get(ticket_id)
    assert (response.status_code, response.json()["error"].startswith("Không có bước 'deploy'"), stored(after.models_json)) == (422, True, {"model": "sonnet"})


async def test_ac7_new_task_with_unknown_effort_is_422_and_creates_no_ticket(office, client) -> None:
    response = await client.post("/api/tasks", json={"title": "Xuất hoá đơn CSV", "template": "code", "model": "opus", "effort": "turbo"})
    assert (response.status_code, response.json()["error"], await office.tickets.list()) == (422, "Effort: low, medium, high, xhigh, max", [])


async def test_ac7_ticket_change_with_unknown_effort_is_422_and_keeps_choice(office, client) -> None:
    ticket_id = await start_ticket(office, {"model": "sonnet"})
    ticket = await office.tickets.get(ticket_id)
    response = await client.post(f"/api/tickets/{ticket.key}/models", json={"model": "opus", "effort": "turbo"})
    after = await office.tickets.get(ticket_id)
    assert (response.status_code, stored(after.models_json)) == (422, {"model": "sonnet"})


async def test_ac7_ticket_change_with_known_effort_is_saved(office, client) -> None:
    ticket_id = await start_ticket(office)
    ticket = await office.tickets.get(ticket_id)
    response = await client.post(f"/api/tickets/{ticket.key}/models", json={"model": "opus", "effort": "high"})
    after = await office.tickets.get(ticket_id)
    assert (response.status_code, stored(after.models_json)) == (200, {"model": "opus", "effort": "high"})


async def test_ac3_ticket_change_is_audited(office, client) -> None:
    ticket_id = await start_ticket(office, {"model": "sonnet"})
    ticket = await office.tickets.get(ticket_id)
    await client.post(f"/api/tickets/{ticket.key}/models", json={"model": "opus"})
    row = await office.db.fetchone("SELECT detail_json FROM audit_log WHERE action = 'ticket:models'")
    assert row is not None and json.loads(row["detail_json"]) == {"from": {"model": "sonnet"}, "to": {"model": "opus"}}


# ---- AC-12: every criterion has a test ----------------------------------------------------------------------------


def test_ac12_each_criterion_from_ac1_to_ac11_has_a_test() -> None:
    names = " ".join(name for name in globals() if name.startswith("test_"))
    js_names = (Path(__file__).parent / "test_static_js.py").read_text(encoding="utf-8")
    missing = [ac for ac in range(1, 12) if not re.search(rf"_ac{ac}_", f"{names} {js_names}")]
    assert missing == []
