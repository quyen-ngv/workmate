"""AO-92: the VIỆC sidebar in a real browser — a ticket without a workflow reads "Không quy trình · đang chạy", the
folded "Đang hẹn" section and the "Đang chạy n/m" line. The page is the real one (index.html, team.js, team.css); the
office's API is a fake held by the test, as in test_answered_cards."""

from __future__ import annotations

import json
from typing import Any

from playwright.async_api import Browser, Page, Route, expect

from .test_answered_cards import BASE, STATIC, TYPES, browser  # noqa: F401  (fixture re-export)

RUNNING = {
    "ticket": "AO-87", "id": 87, "title": "Kích job CI rồi chờ", "stage": None, "stage_title": "Không quy trình", "status": "working",
    "status_label": "đang chạy", "updated_at": "2026-12-20T09:00:00Z",
}  # fmt: skip
SCHEDULED = {"ticket": "AO-95", "title": "Gửi báo cáo quý", "due_at": "2027-01-03"}
OFF_BOARD_RUN = {"ticket": "AO-96", "title": "Đồng bộ kho", "run_id": "run-sync-1"}


def board(tickets: list[dict[str, Any]], *, scheduled: list[dict[str, Any]] | None = None, slots: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "tickets": tickets, "scheduled": scheduled or [], "slots": slots or {"running": 0, "capacity": 4, "runs": []},
        "needs_you": 0, "closed_count": 0, "done_count": 0, "cancelled_count": 0,
    }  # fmt: skip


def detail(key: str, title: str) -> dict[str, Any]:
    ticket = {"id": int(key.split("-")[1]), "key": key, "title": title, "status": "in_progress", "stage": None, "stage_template": None}
    return {"ticket": ticket, "pending": [], "runs": [], "comments": [], "documents": [], "links": []}


def stage_status(key: str) -> dict[str, Any]:
    return {"status": {"ticket": key, "stage": None, "stage_title": "Không quy trình", "status": "working", "status_label": "đang chạy", "steps": []}}


class FakeBoardOffice:
    """/api/board as given, and any ticket it names opens as a ticket without a workflow."""

    def __init__(self, view: dict[str, Any]) -> None:
        self.view = view
        titles = [*view["tickets"], *view["scheduled"], *view["slots"]["runs"]]
        self.titles = {t["ticket"]: t["title"] for t in titles}

    async def handle(self, route: Route) -> None:
        url = route.request.url[len(BASE):].split("?")[0]
        parts = url.split("/")
        if url == "/team":
            html = (STATIC / "index.html").read_text(encoding="utf-8").replace("{{v}}", "1")
            await route.fulfill(body=html, content_type="text/html")
        elif url.startswith("/static/team/"):
            path = STATIC / url.removeprefix("/static/team/")
            await route.fulfill(body=path.read_bytes(), content_type=TYPES.get(path.suffix, "application/octet-stream"))
        elif url == "/api/board":
            await route.fulfill(json=self.view)
        elif url.startswith("/api/tickets/") and len(parts) == 4:
            await route.fulfill(json=detail(parts[3], self.titles.get(parts[3], parts[3])))
        elif url.startswith("/api/tickets/") and url.endswith("/stage"):
            await route.fulfill(json=stage_status(parts[3]))
        elif url == "/api/copilot":
            await route.fulfill(json={"conversation": {"id": "c1"}, "ai": {"name": "Minions"}, "messages": [], "pending": [], "thinking": False})
        else:
            await route.fulfill(json=[] if url.startswith("/api/runs/") else {})


async def open_page(browser: Browser, view: dict[str, Any]) -> Page:
    """The team page with no ticket tab open, its sidebar drawn from `view`."""
    page = await browser.new_page(viewport={"width": 1280, "height": 800})
    await page.add_init_script(f"localStorage.setItem('ao.open', {json.dumps('[]')}); localStorage.setItem('ao.focus', ''); localStorage.setItem('ao.side', '');")
    await page.route(f"{BASE}/**", FakeBoardOffice(view).handle)
    await page.route_web_socket("**/api/ws", lambda ws: None)
    await page.goto(f"{BASE}/team")
    await expect(page.locator("#sidebar .side-title").first).to_be_visible()
    return page


async def test_ac4_dong_ticket_khong_quy_trinh_dang_chay_hien_nhan_khong_quy_trinh_dang_chay(browser) -> None:
    page = await open_page(browser, board([RUNNING]))

    row = page.locator('#sidebar [data-open="AO-87"] .sub')

    await expect(row).to_have_text("AO-87 · Không quy trình · đang chạy")


async def test_ac4_bam_ticket_khong_quy_trinh_mo_tab_co_nut_dung(browser) -> None:
    page = await open_page(browser, board([RUNNING]))

    await page.locator('#sidebar [data-open="AO-87"]').click()

    await expect(page.locator('.pane-head [data-cmd="pause"]')).to_have_text("Dừng")


async def test_ac5_muc_dang_hen_gap_san_ghi_so_ticket_va_khong_nam_trong_viec(browser) -> None:
    page = await open_page(browser, board([], scheduled=[SCHEDULED]))

    head = page.locator("#sidebar [data-scheduled-toggle]")

    await expect(head).to_have_text("Đang hẹn (1)")
    await expect(page.locator('#sidebar [data-open="AO-95"]')).to_have_count(0)


async def test_ac5_mo_muc_dang_hen_hien_ticket_voi_nhan_hen_ngay_thang(browser) -> None:
    page = await open_page(browser, board([], scheduled=[SCHEDULED]))

    await page.locator("#sidebar [data-scheduled-toggle]").click()

    await expect(page.locator('#sidebar [data-open="AO-95"] .sub')).to_have_text("AO-95 · hẹn 03/01")


async def test_ac5_khong_co_ticket_hen_thi_khong_co_muc_dang_hen(browser) -> None:
    page = await open_page(browser, board([RUNNING]))

    head = page.locator("#sidebar [data-scheduled-toggle]")

    await expect(head).to_have_count(0)


async def test_ac6_ba_luot_tren_bon_cho_hien_dang_chay_3_4(browser) -> None:
    page = await open_page(browser, board([RUNNING], slots={"running": 3, "capacity": 4, "runs": []}))

    line = page.locator("#sidebar [data-slots]")

    await expect(line).to_have_text("Đang chạy 3/4")


async def test_ac7_bam_dang_chay_liet_ke_ma_ticket_cua_luot_khong_co_tren_viec(browser) -> None:
    page = await open_page(browser, board([RUNNING], slots={"running": 3, "capacity": 4, "runs": [OFF_BOARD_RUN]}))

    await page.locator("#sidebar [data-slots]").click()

    await expect(page.locator('#overlay .sheet-body [data-open="AO-96"]')).to_have_text("AO-96")


async def test_ac7_bam_ma_ticket_trong_danh_sach_luot_mo_tab_ticket(browser) -> None:
    page = await open_page(browser, board([RUNNING], slots={"running": 3, "capacity": 4, "runs": [OFF_BOARD_RUN]}))
    await page.locator("#sidebar [data-slots]").click()

    await page.locator('#overlay [data-open="AO-96"]').click()

    await expect(page.locator(".pane-head .pane-title .key")).to_have_text("AO-96")


async def test_ac7_khong_co_luot_ticket_nao_danh_sach_bao_trong(browser) -> None:
    page = await open_page(browser, board([RUNNING]))

    await page.locator("#sidebar [data-slots]").click()

    await expect(page.locator("#overlay .sheet-body")).to_have_text("Không có lượt ticket nào đang chạy.")
