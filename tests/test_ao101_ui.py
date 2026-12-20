"""AO-101: the cards of Kết nối › Model AI in a real browser; the office's API is the fake of AO-72 (test_ui_overhaul.py)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import pytest
from playwright.async_api import Page, Route, expect

from .test_answered_cards import BASE, browser  # noqa: F401  (fixture)
from .test_ui_overhaul import CLIS, FakeOffice, open_page, shot


class ModelOffice(FakeOffice):
    """GET /api/setup/clis?prefix= answers that one CLI, now signed in, as the real "Kiểm tra" does."""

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
    await card.locator("[data-template-key]").fill("sk-ds-7f3a")
    await card.locator("[data-template-add]").click()

    await posted(office, 1)
    assert office.posted[0] == ("/api/connections", {"id": "deepseek", "use": "openai_compatible", "secret": {"api_key": "sk-ds-7f3a"},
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
    await connections.fill('[data-c="claude_api_key"]', "sk-ant-api03-gia")
    await connections.click("[data-save-claude-api-key]")

    await posted(office, 1)
    assert office.posted == [("/api/setup/claude-api-key", {"api_key": "sk-ant-api03-gia"})]  # TC-32


async def test_ao101_ac11_settings_has_only_a_link_to_the_claude_card(browser, office: ModelOffice) -> None:  # noqa: F811
    page = await open_page(browser, office, focus=None)
    await page.click('[data-page="setup"]')
    await page.locator("[data-claude-open]").wait_for()

    found = (await page.locator('[data-c="claude_token"], [data-c="claude_api_key"]').count(), await page.locator("[data-claude-open]").count())

    assert found == (0, 1)  # TC-32
    await page.close()
