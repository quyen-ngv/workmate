"""AO-78 in a real browser: the card of what the run after a done ticket proposes (ticket chat and Cần tôi), and the
"Chỉ số theo dõi" part of the Số đo page. The office's API is a fake held by the test (tests/test_answered_cards.py)."""

from __future__ import annotations

from typing import Any

from playwright.async_api import Route, expect

from .test_answered_cards import BASE, KEY, FakeOffice, browser, card, open_page, row  # noqa: F401  (fixture re-export)

TRACKING = {
    "understand_runs": 4, "understand_cost_usd": 0.35, "understand_tool_calls": 10.5, "done": 3,
    "drafts": {"skill": 1, "memory": 2, "kb": 1}, "drafts_per_3_done": 2.0, "learn_runs": 3, "learn_cost_usd": 0.04,
    "context": {"memories": 8, "kb": 5, "skills": 30, "similar": 6, "skills_used": 2, "similar_used": 3},
}  # fmt: skip


def learned(id_: str) -> dict[str, Any]:
    items = [
        {"n": 1, "type": "skill", "ref": "release-checklist", "owner": "Minions", "title": "release-checklist", "text": "Trước khi gộp nhánh phát hành"},
        {"n": 2, "type": "memory", "ref": 11, "title": "lesson", "text": "Dự án cappybara: chạy ruff check, không chạy ruff format."},
        {"n": 3, "type": "kb", "ref": 7, "title": "Hàng đợi dự án tắt mặc định", "text": "one_at_a_time mặc định tắt từ AO-47."},
    ]
    return {"id": id_, "kind": "review_learned", "payload": {"ticket": KEY, "items": items}}


class MetricsOffice(FakeOffice):
    async def handle(self, route: Route) -> None:
        if route.request.url[len(BASE):].startswith("/api/metrics"):
            await route.fulfill(json={"tickets": 3, "closed": 3, "done": 3, "cancelled": 0, "open": 0, "merged": 3, "per_ticket": {},
                                      "reopened": 0, "gates_answered": 3, "gates_rejected": 0, "waived": 0, "forced": 0,
                                      "stages": [], "checks": [], "waits": {"reasons": [], "tickets": []}, "tracking": TRACKING})  # fmt: skip
            return
        await super().handle(route)


async def test_ac8_the_liet_ke_moi_muc_moi_muc_co_xac_nhan_va_bo(browser):
    office = FakeOffice([learned("l1")], board=[{**row(KEY, "done"), "needs_viewer": True}])
    page = await open_page(browser, office)

    rows = card(page, "l1").locator("[data-n]")

    await expect(rows).to_have_count(3)
    await expect(card(page, "l1").get_by_role("button", name="xác nhận", pressed=True)).to_have_count(3)
    await expect(card(page, "l1").get_by_role("button", name="bỏ", exact=True)).to_have_count(3)


async def test_ac8_the_hien_trong_can_toi(browser):
    office = FakeOffice([learned("l1")], board=[{**row(KEY, "done"), "needs_viewer": True}])
    page = await open_page(browser, office)

    await page.locator('button[data-page="inbox"]').click()

    await expect(page.locator(f'#overlay [data-inbox="{KEY}"] [data-card="l1"] [data-n]')).to_have_count(3)


async def test_ac8_bo_muc_2_roi_luu_gui_lua_chon_tung_muc(browser):
    office = FakeOffice([learned("l1")], board=[{**row(KEY, "done"), "needs_viewer": True}])
    page = await open_page(browser, office)

    await card(page, "l1").locator('[data-n="2"]').get_by_role("button", name="bỏ", exact=True).click()
    await card(page, "l1").get_by_role("button", name="Lưu: giữ 2, bỏ 1").click()

    await expect(card(page, "l1").locator(".card-done")).to_have_count(1)
    assert office.answers == [("l1", {"approved": True, "items": [{"n": 1, "keep": True}, {"n": 2, "keep": False}, {"n": 3, "keep": True}]})]


async def test_ac8_chon_bo_trong_can_toi_giu_lua_chon_o_the_cua_ticket(browser):
    office = FakeOffice([learned("l1")], board=[{**row(KEY, "done"), "needs_viewer": True}])
    page = await open_page(browser, office)
    await page.locator('button[data-page="inbox"]').click()

    await page.locator('#overlay [data-card="l1"] [data-n="2"]').get_by_role("button", name="bỏ", exact=True).click()

    pane = page.locator(f'.pane[data-pane="{KEY}"] [data-card="l1"] [data-n="2"]')
    await expect(pane.get_by_role("button", name="bỏ", exact=True)).to_have_attribute("aria-pressed", "true")


async def test_ac15_trang_so_do_hien_chi_so_theo_doi(browser):
    office = MetricsOffice([])
    page = await open_page(browser, office)

    await page.locator('button[data-page="metrics"]').click()

    tiles = page.locator("[data-tracking]").first
    await expect(page.get_by_role("heading", name="Chỉ số theo dõi")).to_be_visible()
    await expect(tiles).to_contain_text("$ / run understand")
    await expect(tiles).to_contain_text("10.5")
    await expect(tiles).to_contain_text("Skill + KB nháp / 3 ticket xong")
    await expect(page.locator('[data-tracking="context"] tr', has_text="Skill").locator("td")).to_have_text(["Skill", "30", "2"])
