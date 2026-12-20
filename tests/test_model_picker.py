"""AO-72: the model picker saves a provider's model like any other (AO-10 models_json), and the team form has one too."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from minions.ports.connection import ConnectionSpec

from .test_ticket_models import client, office, runtime, start_ticket  # noqa: F401  (fixtures)

DEEPSEEK = "openrouter:deepseek/deepseek-chat"
TEAM_JS = Path(__file__).resolve().parents[1] / "src" / "minions" / "web" / "static" / "team" / "team.js"


async def connect_openrouter(office) -> None:
    config = {"base_url": "https://openrouter.example/api/v1", "models": {"deepseek/deepseek-chat": {"input_price": 0.27, "output_price": 1.1}}}
    await office.connections.save(ConnectionSpec(id="openrouter", use="openai_compatible", config=config), secret={"api_key": "sk-test-AO72"})


async def test_ac1_provider_model_for_ticket_and_plan_is_saved_in_models_json(office, client) -> None:
    await connect_openrouter(office)
    ticket = await office.tickets.get(await start_ticket(office))

    await client.post(f"/api/tickets/{ticket.key}/models", json={"stage": None, "model": DEEPSEEK, "effort": ""})
    response = await client.post(f"/api/tickets/{ticket.key}/models", json={"stage": "plan", "model": DEEPSEEK, "effort": ""})

    assert json.loads(response.json()["models_json"]) == {"model": DEEPSEEK, "stages": {"plan": {"model": DEEPSEEK}}}


async def test_ac5_empty_team_model_clears_it_and_keeps_the_other_settings(office, client) -> None:
    team = (await client.get("/api/team")).json()["teams"][0]
    await client.put(f"/api/teams/{team['id']}", json={"name": team["name"], "settings": {"model": "opus", "jira_jql": "project = PAY"}})

    response = await client.put(f"/api/teams/{team['id']}", json={"name": team["name"], "settings": {"jira_jql": "project = PAY", "default_template": "code", "model": None}})

    assert (response.json()["settings"]["model"], response.json()["settings"]["jira_jql"]) == (None, "project = PAY")


def _between(text: str, start: str, end: str) -> str:
    index = text.index(start)
    return text[index : text.index(end, index)]


@pytest.mark.parametrize(
    ("start", "end"),
    [
        ("function aiForm(", "async function pageSetup("),
        ("async function pageNewTask(", "// What the ticket spent"),
        ("async function pageTicketModels(", "function roundLimitText("),
        ("function aiSourcesHtml(", "const EFFORT_VI"),
    ],
)
def test_ac5_every_model_picker_builds_its_list_with_model_options(start: str, end: str) -> None:
    page = _between(TEAM_JS.read_text(encoding="utf-8"), start, end)

    # modelField() puts the select and its browse button on one row (AO-103)
    assert ("modelOptions(" in page, "modelField(" in page) == (True, True)


def test_ac5_team_form_sends_the_chosen_model_in_its_settings() -> None:
    handler = _between(TEAM_JS.read_text(encoding="utf-8"), "if (ds.teamSave)", "// What is typed or chosen")

    assert 'model: v("model") || null' in handler
