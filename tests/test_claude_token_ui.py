"""AO-98: the Claude token box (on Kết nối › Model AI since AO-101) in a real browser; the office's API is a fake held by
the test."""

from __future__ import annotations

import secrets
from collections.abc import AsyncIterator
from typing import Any

import pytest
from playwright.async_api import Page, Route, expect

from .test_answered_cards import browser  # noqa: F401  (fixture)
from .test_ui_overhaul import FakeOffice, open_page

TOKEN = f"oauth-gia-{secrets.token_hex(16)}"


class TokenOffice(FakeOffice):
    """The setup API keeps only whether a token is saved, as the real one does."""

    def __init__(self, *, configured: bool) -> None:
        super().__init__()
        self.configured = configured

    def answers(self) -> dict[str, Any]:
        answers = super().answers()
        answers["/api/setup"]["connections"] = {"telegram": {}, "claude_token": {"configured": self.configured}}
        return answers

    async def handle(self, route: Route) -> None:
        url = route.request.url.split("?")[0]
        if url.endswith("/api/setup/claude-token"):
            self.configured = True
        elif url.endswith("/api/setup/claude-token/off"):
            self.configured = False
        await super().handle(route)


async def setup_page(browser, office: TokenOffice) -> Page:  # noqa: F811
    # AO-101 AC-11 moved the token box to the Claude card of Kết nối › Model AI; Cài đặt links there
    page = await open_page(browser, office, focus=None)
    await page.click('[data-page="setup"]')
    await page.click("[data-claude-open]")
    await page.locator("[data-claude-token]").wait_for()
    return page


@pytest.fixture
async def empty(browser) -> AsyncIterator[tuple[Page, TokenOffice]]:  # noqa: F811
    office = TokenOffice(configured=False)
    page = await setup_page(browser, office)
    yield page, office
    await page.close()


@pytest.fixture
async def saved(browser) -> AsyncIterator[tuple[Page, TokenOffice]]:  # noqa: F811
    office = TokenOffice(configured=True)
    page = await setup_page(browser, office)
    yield page, office
    await page.close()


async def test_ac9_chua_nhap_token_co_o_mat_khau_va_nut_luu(empty) -> None:
    page, _office = empty

    box = page.locator("[data-claude-token]")

    await expect(box.locator('input[data-c="claude_token"]')).to_have_attribute("type", "password")
    await expect(box.locator("[data-save-claude-token]")).to_have_text("Lưu")
    await expect(box.locator("[data-claude-token-off]")).to_have_count(0)


async def test_ac9_chua_nhap_token_huong_dan_co_lenh_va_tac_dung(empty) -> None:
    page, _office = empty

    guide = page.locator("[data-claude-token] .b")

    await expect(guide).to_contain_text("claude setup-token")
    await expect(guide).to_contain_text("bỏ email khỏi prompt")


async def test_ac9_bam_luu_o_rong_bao_loi_tai_cho_khong_goi_api(empty) -> None:
    page, office = empty

    await page.click("[data-save-claude-token]")

    await expect(page.locator("[data-claude-token-error]")).to_have_text("Dán token do lệnh claude setup-token in ra rồi bấm Lưu.")
    assert office.posted == []


async def test_ac9_bam_luu_gui_token_toi_api(empty) -> None:
    page, office = empty

    await page.fill('[data-c="claude_token"]', TOKEN)
    await page.click("[data-save-claude-token]")

    await expect(page.locator("[data-claude-token] .chip")).to_contain_text("Đã nhập")
    assert office.posted == [("/api/setup/claude-token", {"token": TOKEN})]


async def test_ac10_da_nhap_token_thay_trang_thai_va_nut_xoa(saved) -> None:
    page, _office = saved

    box = page.locator("[data-claude-token]")

    await expect(box.locator(".chip")).to_contain_text("Đã nhập")
    await expect(box.locator("[data-claude-token-off]")).to_have_text("Xoá")


async def test_ac10_sau_khi_luu_trang_khong_con_gia_tri_token(empty) -> None:
    page, _office = empty
    await page.fill('[data-c="claude_token"]', TOKEN)
    await page.click("[data-save-claude-token]")
    await expect(page.locator("[data-claude-token-off]")).to_be_visible()

    html = await page.content()

    assert TOKEN not in html
    await expect(page.locator('[data-c="claude_token"]')).to_have_value("")


async def test_ac11_bam_xoa_goi_api_xoa_token(saved) -> None:
    page, office = saved
    page.on("dialog", lambda dialog: dialog.accept())

    await page.click("[data-claude-token-off]")

    await expect(page.locator("[data-claude-token] .chip")).to_have_text("Chưa nhập")
    assert office.posted == [("/api/setup/claude-token/off", None)]
