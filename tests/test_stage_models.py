"""AO-77: the office's model of a stage (Settings › AI › Model theo stage) sits under the ticket's choice and over the
team and Settings › AI; it never moves an office on Kiro or a model provider to Claude."""

from __future__ import annotations

import contextlib
import json
from collections.abc import AsyncIterator, Iterator

import pytest
import yaml
from fastapi.testclient import TestClient

from minions.app import Office
from minions.config import Settings
from minions.domain.work import Ticket
from minions.services.models import reviewer_model
from minions.web.server import create_app

from .fakes import FakeRuntime
from .seed import install_positions, seed_db
from .test_web import HEADERS, TOKEN, login

OPUS = "claude-opus-5-5"
SONNET = "claude-sonnet-5-5"
HAIKU = "claude-haiku-5-5"


@pytest.fixture
async def office(tmp_path) -> AsyncIterator[Office]:
    o = Office(Settings(data_dir=tmp_path / "home", ai_model=OPUS), runtime=FakeRuntime(scripts=[]))
    seed_db(o.settings.db_path)
    await o.open()
    await install_positions(o)
    yield o
    await o.close()


async def stage_model(office: Office, stage: str, models: dict | None = None) -> str:
    ai = await office.ensure_ai()
    ticket = Ticket(id=1, key="AO-12", title="Thêm cột hạn chót", stage=stage, models_json=json.dumps(models) if models else None)
    model, _ = await office.executor.ticket_model(ticket, ai, await office.org.get_position(ai.position_id))
    return model


async def test_ao77_ac6_close_turn_runs_on_sonnet_by_default(office: Office) -> None:
    model = await stage_model(office, "close")

    assert model == SONNET  # TC-11


async def test_ao77_ac6_pr_turn_runs_on_sonnet_by_default(office: Office) -> None:
    model = await stage_model(office, "pr")

    assert model == SONNET  # TC-12


async def test_ao77_ac6_stage_not_listed_follows_settings_ai(office: Office) -> None:
    model = await stage_model(office, "build")

    assert model == OPUS  # TC-13


async def test_ao77_ac6_stage_model_left_empty_follows_settings_ai(office: Office) -> None:
    office.settings.stage_models = {**office.settings.stage_models, "close": ""}

    model = await stage_model(office, "close")

    assert model == OPUS  # TC-13


async def test_ao77_ac6_office_on_kiro_stays_on_kiro_at_close(office: Office) -> None:
    office.settings.ai_model = "kiro"

    model = await stage_model(office, "close")

    assert model == "kiro"  # TC-14


@pytest.mark.parametrize("cli_model", ["codex", "gemini-cli", "codex:gpt-5-codex"])
async def test_ao77_ac6_office_on_another_cli_agent_stays_on_it_at_close(office: Office, cli_model: str) -> None:
    office.settings.ai_model = cli_model

    model = await stage_model(office, "close")

    assert model == cli_model  # TC-14


async def test_ao77_ac6_office_on_a_model_provider_stays_on_it_at_close(office: Office) -> None:
    office.settings.ai_model = "ollama:qwen2.5-coder:32b"

    model = await stage_model(office, "close")

    assert model == "ollama:qwen2.5-coder:32b"  # TC-14


async def test_ao77_ac7_ticket_model_wins_over_the_stage_model(office: Office) -> None:
    model = await stage_model(office, "close", {"model": OPUS})

    assert model == OPUS  # TC-15


async def test_ao77_ac7_ticket_stage_choice_wins_over_its_ticket_choice(office: Office) -> None:
    model = await stage_model(office, "close", {"model": HAIKU, "stages": {"close": {"model": OPUS}}})

    assert model == OPUS  # TC-16


# ---- AO-101: a stage model that is not Claude always counts (R-3) --------------------------------------------------


async def test_ao101_ac12_stage_set_to_a_provider_model_runs_on_it_over_an_office_on_a_provider(office: Office) -> None:
    office.settings.ai_model = "openrouter:x"
    office.settings.stage_models = {**office.settings.stage_models, "close": "deepseek:y"}

    model = await stage_model(office, "close")

    assert model == "deepseek:y"  # TC-33


async def test_ao101_ac13_stage_left_on_sonnet_follows_an_office_on_a_provider(office: Office) -> None:
    office.settings.ai_model = "openrouter:x"

    model = await stage_model(office, "close")

    assert model == "openrouter:x"  # TC-34


@pytest.mark.parametrize(
    ("stage", "following", "expected"),
    [
        (SONNET, OPUS, SONNET),
        (SONNET, "openrouter:x", "openrouter:x"),
        ("codex", OPUS, "codex"),
        ("codex", "openrouter:x", "codex"),
        ("deepseek:y", OPUS, "deepseek:y"),
        ("deepseek:y", "openrouter:x", "deepseek:y"),
        ("", OPUS, OPUS),
        ("", "openrouter:x", "openrouter:x"),
    ],
)
def test_ao101_ac12_reviewer_model_by_kind_of_stage_model_and_following_level(stage: str, following: str, expected: str) -> None:
    model = reviewer_model(None, {"reviewer": stage}, [following])

    assert model == expected  # TC-35


async def test_ao101_ac13_nothing_configured_keeps_every_stage_as_before(office: Office) -> None:
    models = [await stage_model(office, stage) for stage in ("understand", "plan", "build", "pr", "close")]

    assert models == [OPUS, OPUS, OPUS, SONNET, SONNET]  # TC-36


# ---- AC-9: Settings › AI › Model theo stage ------------------------------------------------------------------------


@pytest.fixture
def web(tmp_path) -> Iterator[tuple[Office, TestClient]]:
    office = Office(Settings(data_dir=tmp_path / "home", ai_model=OPUS), runtime=FakeRuntime(scripts=[]))
    app = create_app(office, TOKEN)

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        seed_db(office.settings.db_path)
        await office.open()
        await install_positions(office)
        yield
        await office.db.close()

    app.router.lifespan_context = lifespan
    with TestClient(app, base_url="http://localhost:8765") as client:
        login(client)
        yield office, client


def test_ao77_ac9_settings_list_reviewer_close_pr_on_sonnet(web: tuple[Office, TestClient]) -> None:
    _, client = web

    setup = client.get("/api/setup").json()

    assert setup["ai"]["stage_models"] == {"reviewer": SONNET, "close": SONNET, "pr": SONNET}  # TC-20


def test_ao77_ac9_changed_close_model_is_saved_and_used_by_the_next_close_turn(web: tuple[Office, TestClient]) -> None:
    office, client = web

    client.post("/api/setup/stage-models", json={"stage_models": {"close": HAIKU}}, headers=HEADERS)

    saved = yaml.safe_load(office.settings.config_path.read_text(encoding="utf-8"))["stage_models"]
    assert saved == {"reviewer": SONNET, "close": HAIKU, "pr": SONNET}  # TC-21
    assert client.portal.call(stage_model, office, "close") == HAIKU


def test_ao77_ac9_cleared_close_model_follows_settings_ai(web: tuple[Office, TestClient]) -> None:
    office, client = web

    client.post("/api/setup/stage-models", json={"stage_models": {"close": ""}}, headers=HEADERS)

    assert client.portal.call(stage_model, office, "close") == OPUS  # TC-22


def test_ao77_ac9_stage_without_a_name_is_refused(web: tuple[Office, TestClient]) -> None:
    _, client = web

    response = client.post("/api/setup/stage-models", json={"stage_models": {" ": HAIKU}}, headers=HEADERS)

    assert (response.status_code, response.json()["detail"]) == (422, "Thiếu tên stage")
