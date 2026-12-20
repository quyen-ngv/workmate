"""AO-101: the cards of Kết nối › Model AI in a real browser; the office's API is the fake of AO-72 (test_ui_overhaul.py)."""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import AsyncIterator

import pytest
from playwright.async_api import Page, Route, expect

from .test_answered_cards import BASE, browser  # noqa: F401  (fixture)
from .test_ui_overhaul import CLIS, FakeOffice, open_page, shot

FAKE_KEY = f"khoa-gia-{secrets.token_hex(8)}"  # made at run time: no key-like text in the repo
OLLAMA = {"id": "ollama-may", "name": "Ollama", "base_url": "http://127.0.0.1:11434/v1", "models": {"qwen2.5-coder:32b": {"tools": True}, "llama3.1:8b": {"tools": True}}}
REASONER = {"input_price": 0.55, "output_price": 2.19, "context_window": 128000, "tools": False}


class ModelOffice(FakeOffice):
    """GET /api/setup/clis?prefix= answers that one CLI, now signed in, as the real "Kiểm tra" does. `local` is what
    GET /api/connections/local finds; `stage_models` the office's model per stage; `extra_providers` more connections."""

    def __init__(self) -> None:
        super().__init__()
        self.local: list[dict] = []
        self.stage_models: dict[str, str] = {}
        self.extra_providers: list[dict] = []

    def answers(self) -> dict:
        answers = super().answers()
        [models] = [a for a in answers["/api/connections"] if a["name"] == "openai_compatible"]
        models["connections"] = [*models["connections"], *self.extra_providers]
        answers["/api/connections/local"] = self.local
        answers["/api/setup"]["ai"]["stage_models"] = self.stage_models
        return answers

    async def handle(self, route: Route) -> None:
        url = route.request.url[len(BASE):]
        if url.startswith("/api/setup/clis?prefix="):
            prefix = url.split("=", 1)[1]
            self.posted.append((url, None))
            await route.fulfill(json=[{**cli, "state": "ready"} for cli in CLIS if cli["prefix"] == prefix])
            return
        await super().handle(route)


async def posted(office: FakeOffice, count: int) -> None:
    async with asyncio.timeout(5):
        while len(office.posted) < count:
            await asyncio.sleep(0.02)


@pytest.fixture
def office() -> ModelOffice:
    return ModelOffice()


@pytest.fixture
async def connections(browser, office: ModelOffice) -> AsyncIterator[Page]:  # noqa: F811
    page = await open_page(browser, office, focus=None)
    await page.click('[data-page="connections"]')
    await page.locator("[data-claude-card]").wait_for()
    yield page
    await page.close()


# ---- AC-1: a ready-made provider takes only a key ------------------------------------------------------------------


async def test_ao101_ac1_template_card_with_a_key_saves_the_connection(connections: Page, office: ModelOffice) -> None:
    card = connections.locator('[data-template="deepseek"]')
    await expect(card).to_contain_text("128k context · $0.55 / $2.19 mỗi 1M")
    await shot(connections, "ao101-ac1-templates")
    await card.locator("[data-template-key]").fill(FAKE_KEY)
    await card.locator("[data-template-add]").click()

    await posted(office, 1)
    assert office.posted[0] == ("/api/connections", {"id": "deepseek", "use": "openai_compatible", "secret": {"api_key": FAKE_KEY},
                                                     "config": {"base_url": "https://api.deepseek.com", "catalog": "deepseek", "auth_header": "bearer",
                                                                "models": {"deepseek-v4-pro": {}, "deepseek-flash": {}}}})  # TC-1


async def test_ao101_ac1_template_without_a_key_says_so_and_saves_nothing(connections: Page, office: ModelOffice) -> None:
    card = connections.locator('[data-template="deepseek"]')

    await card.locator("[data-template-add]").click()

    await expect(card.locator("[data-template-error]")).to_have_text("Dán API key")
    assert office.posted == []  # TC-2


# ---- AC-3: a failed catalog update says why ------------------------------------------------------------------------


async def test_ao101_ac3_failed_catalog_update_shows_the_error_on_the_page(connections: Page, office: ModelOffice) -> None:
    office.fail.add("/api/model-catalog/update")

    await connections.click("[data-catalog-update]")

    await expect(connections.locator("[data-catalog-error]")).to_contain_text("Danh mục cũ vẫn dùng")  # TC-6


# ---- AC-7: an LLM server running here is one click away ------------------------------------------------------------


async def test_ao101_ac7_local_server_card_adds_the_connection_in_one_click(browser, office: ModelOffice) -> None:  # noqa: F811
    office.local = [OLLAMA]
    page = await open_page(browser, office, focus=None)
    await page.click('[data-page="connections"]')
    await page.locator('[data-local="ollama-may"]').wait_for()
    await shot(page, "ao101-ac7-local")

    await page.click('[data-local-add="ollama-may"]')

    await posted(office, 1)
    assert office.posted[0] == ("/api/connections", {"id": "ollama-may", "use": "openai_compatible", "config": {"base_url": OLLAMA["base_url"], "models": OLLAMA["models"]}})  # TC-21
    await page.close()


async def test_ao101_ac8_no_local_server_shows_no_card(connections: Page) -> None:
    cards = connections.locator("[data-local]")

    await expect(cards).to_have_count(0)  # TC-24


# ---- AC-15: the stage picker shows price and the tool calling warning --------------------------------------------


async def test_ao101_ac15_stage_picker_line_shows_price_and_no_tool_calling(browser, office: ModelOffice) -> None:  # noqa: F811
    office.stage_models = {"reviewer": "deepseek:deepseek-reasoner"}
    reasoner = {"id": "deepseek", "use": "openai_compatible", "enabled": True, "write": False, "description": "", "secret_ref": "conn_deepseek",
                "config": {"base_url": "https://api.deepseek.com", "models": {"deepseek-reasoner": {}}}, "models_effective": {"deepseek-reasoner": REASONER}, "health": {"state": "ok"}}
    office.extra_providers = [reasoner]
    page = await open_page(browser, office, focus=None)
    await page.click('[data-page="setup"]')
    option = page.locator('[data-stage-model="reviewer"] option[value="deepseek:deepseek-reasoner"]')

    await expect(option).to_have_text("deepseek · deepseek-reasoner · $0.55 / $2.19 mỗi 1M · không có tool calling")  # TC-39
    await page.click('[data-stage-models] [data-model-browse]')
    await shot(page, "ao101-ac15-stage-picker")
    await page.close()


# ---- AC-9: one card per CLI with its state and "Kiểm tra" ------------------------------------------------------------


async def test_ao101_ac9_cli_cards_show_their_state(connections: Page) -> None:
    states = connections.locator("[data-cli] [data-cli-state]")

    await expect(states).to_have_text(["sẵn sàng", "chưa cài"])  # TC-26
    await connections.locator('[data-cli="goose"]').scroll_into_view_if_needed()
    await shot(connections, "ao101-ac9-clis")


async def test_ao101_ac9_check_reads_that_cli_again(connections: Page, office: ModelOffice) -> None:
    await connections.click('[data-cli-check="goose"]')

    await expect(connections.locator('[data-cli="goose"] [data-cli-state]')).to_have_text("sẵn sàng")
    assert office.posted == [("/api/setup/clis?prefix=goose", None)]  # TC-27


# ---- AC-11: Claude's token and API key on the Claude card; Cài đặt only links there -------------------------------


async def test_ao101_ac11_claude_card_has_the_token_and_the_api_key_boxes(connections: Page) -> None:
    card = connections.locator("[data-claude-card]")

    await expect(card.locator('input[type="password"]')).to_have_count(2)  # TC-32
    await shot(connections, "ao101-ac11-claude-card")


async def test_ao101_ac11_api_key_saved_from_the_claude_card(connections: Page, office: ModelOffice) -> None:
    await connections.fill('[data-c="claude_api_key"]', FAKE_KEY)
    await connections.click("[data-save-claude-api-key]")

    await posted(office, 1)
    assert office.posted == [("/api/setup/claude-api-key", {"api_key": FAKE_KEY})]  # TC-32


async def test_ao101_ac11_settings_has_only_a_link_to_the_claude_card(browser, office: ModelOffice) -> None:  # noqa: F811
    page = await open_page(browser, office, focus=None)
    await page.click('[data-page="setup"]')
    await page.locator("[data-claude-open]").wait_for()

    found = (await page.locator('[data-c="claude_token"], [data-c="claude_api_key"]').count(), await page.locator("[data-claude-open]").count())

    assert found == (0, 1)  # TC-32
    await page.close()
